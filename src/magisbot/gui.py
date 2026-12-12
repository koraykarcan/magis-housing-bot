"""Desktop control panel (tkinter) for Magis Housing Bot."""

from __future__ import annotations

import contextlib
import logging
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import messagebox, scrolledtext, ttk

import requests

from magisbot import __version__
from magisbot.config import (
    MIN_CHECK_INTERVAL,
    Config,
    ConfigError,
    Recipient,
    default_config_path,
    load_config,
    save_config,
    state_path_for_config,
)
from magisbot.monitor import MagisMonitor
from magisbot.source import MagisClient, MagisError, filter_listings
from magisbot.state import StateStore
from magisbot.telegram import TelegramClient, TokenRedactingFilter

logger = logging.getLogger("magisbot.gui")

RELEASES_API_URL = "https://api.github.com/repos/koraykarcan/magis-housing-bot/releases/latest"
RELEASES_PAGE_PREFIX = "https://github.com/koraykarcan/magis-housing-bot/releases"

# Visual palette: warm orange accent on dark surfaces.
ACCENT_BG = "#18181B"
ACCENT_ORANGE = "#F97316"
LOG_BG = "#111318"
LOG_FG = "#F4F4F5"


def _parse_version(raw: str) -> tuple[int, ...]:
    cleaned = raw.strip().lstrip("vV")
    parts: list[int] = []
    for piece in cleaned.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) or (0,)


def check_latest_release(*, timeout: int = 10) -> tuple[str, str] | None:
    """Query the public GitHub Releases API (no token) and return (version, html_url) if newer."""
    response = requests.get(
        RELEASES_API_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"MagisHousingBot/{__version__}",
        },
        timeout=timeout,
        verify=True,
        allow_redirects=False,
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    data = response.json()
    tag = str(data.get("tag_name") or "").strip()
    html_url = str(data.get("html_url") or "").strip()
    if not tag or not html_url.startswith(RELEASES_PAGE_PREFIX):
        return None
    if _parse_version(tag) > _parse_version(__version__):
        return tag.lstrip("vV"), html_url
    return None


class _QueueLogHandler(logging.Handler):
    """Thread-safe log handler pushing formatted lines onto a queue."""

    def __init__(self, log_queue: queue.Queue[str]) -> None:
        super().__init__()
        self.log_queue = log_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.log_queue.put_nowait(self.format(record))
        except Exception:
            self.handleError(record)


class MagisBotWindow:
    """Single-bot desktop window for configuring and running Magis Housing Bot."""

    def __init__(self, root: tk.Tk, *, config_path: Path, verbose: bool = False) -> None:
        self.root = root
        self.config_path = config_path.expanduser()
        self.verbose = verbose

        self.root.title(f"Magis Housing Bot v{__version__}")
        self.root.geometry("1040x740")
        self.root.minsize(880, 620)

        self._config: Config = self._safe_load_config()
        self._monitor: MagisMonitor | None = None
        self._monitor_thread: threading.Thread | None = None
        self._tray_icon = None

        self._discovered_cities: list[str] = []
        self._city_vars: dict[str, tk.BooleanVar] = {}
        self._recipient_rows: list[tuple[tk.StringVar, tk.StringVar, ttk.Frame]] = []

        self._log_queue: queue.Queue[str] = queue.Queue()
        self._redactor = TokenRedactingFilter(
            [self._config.telegram_token] if self._config.telegram_token else ()
        )
        self._setup_logging()
        self._build_ui()
        self._populate_from_config(self._config)
        self._setup_optional_tray()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_ui()
        self._refresh_cities_async()

        logger.info("Magis Housing Bot v%s ready. Config: %s", __version__, self.config_path)

    def _safe_load_config(self) -> Config:
        try:
            return load_config(self.config_path)
        except ConfigError as exc:
            logger.warning("Config load error: %s", exc)
            return Config()

    def _setup_logging(self) -> None:
        level = logging.DEBUG if self.verbose else logging.INFO
        pkg_logger = logging.getLogger("magisbot")
        pkg_logger.setLevel(level)

        self._queue_handler = _QueueLogHandler(self._log_queue)
        self._queue_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
        )
        self._queue_handler.addFilter(self._redactor)
        pkg_logger.addHandler(self._queue_handler)
        pkg_logger.addFilter(self._redactor)

    def _build_ui(self) -> None:
        # ── Top Header Banner ─────────────────────────────────────────────
        header = tk.Frame(self.root, bg=ACCENT_BG, pady=10, padx=16)
        header.pack(side=tk.TOP, fill=tk.X)

        title_box = tk.Frame(header, bg=ACCENT_BG)
        title_box.pack(side=tk.LEFT)
        tk.Label(
            title_box,
            text="Magis Housing Bot",
            bg=ACCENT_BG,
            fg="#FFFFFF",
            font=("Helvetica", 15, "bold"),
        ).pack(side=tk.LEFT)
        tk.Label(
            title_box,
            text=f"  v{__version__}",
            bg=ACCENT_BG,
            fg=ACCENT_ORANGE,
            font=("Helvetica", 11, "bold"),
        ).pack(side=tk.LEFT, pady=(3, 0))

        self.status_badge = tk.Label(
            header,
            text="STOPPED",
            bg="#3F3F46",
            fg="#FFFFFF",
            font=("Helvetica", 10, "bold"),
            padx=12,
            pady=4,
        )
        self.status_badge.pack(side=tk.RIGHT)

        accent_bar = tk.Frame(self.root, bg=ACCENT_ORANGE, height=3)
        accent_bar.pack(side=tk.TOP, fill=tk.X)

        # ── Main Split Pane ───────────────────────────────────────────────
        body = ttk.Frame(self.root, padding=10)
        body.pack(fill=tk.BOTH, expand=True)

        # Left column: scrollable settings pane + pinned controls at bottom
        left_outer = ttk.Frame(body, width=460)
        left_outer.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        left_outer.pack_propagate(False)

        # Pin Start/Stop/Save/Check/Updates at the bottom so they are always visible
        controls_dock = ttk.Frame(left_outer)
        controls_dock.pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0))
        self._build_controls_section(controls_dock)

        scroll_host = ttk.Frame(left_outer)
        scroll_host.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        canvas = tk.Canvas(scroll_host, highlightthickness=0)
        scrollbar = ttk.Scrollbar(scroll_host, orient="vertical", command=canvas.yview)
        self._settings_inner = ttk.Frame(canvas)
        self._settings_inner.bind(
            "<Configure>",
            lambda _e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas_window = canvas.create_window((0, 0), window=self._settings_inner, anchor="nw")
        canvas.bind(
            "<Configure>",
            lambda e: canvas.itemconfigure(canvas_window, width=e.width),
        )
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self._build_telegram_section(self._settings_inner)
        self._build_locations_section(self._settings_inner)
        self._build_filters_section(self._settings_inner)

        # Right column: live logs
        right_frame = ttk.LabelFrame(body, text="Live Activity Log", padding=8)
        right_frame.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)

        self.log_text = scrolledtext.ScrolledText(
            right_frame,
            state="disabled",
            bg=LOG_BG,
            fg=LOG_FG,
            insertbackground="#FFFFFF",
            font=("Menlo" if sys.platform == "darwin" else "Consolas", 10),
            wrap=tk.WORD,
            relief=tk.FLAT,
            padx=8,
            pady=8,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

        log_footer = ttk.Frame(right_frame)
        log_footer.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(
            log_footer,
            text=f"Config: {self.config_path}",
            foreground="#71717A",
        ).pack(side=tk.LEFT)
        ttk.Button(log_footer, text="Clear Log", command=self._clear_log).pack(side=tk.RIGHT)

    def _build_telegram_section(self, parent: ttk.Frame) -> None:
        frame = ttk.LabelFrame(parent, text="Telegram", padding=8)
        frame.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(frame, text="Bot Token:").grid(row=0, column=0, sticky=tk.W, pady=3)
        self.token_var = tk.StringVar()
        self.token_entry = ttk.Entry(frame, textvariable=self.token_var, width=28, show="•")
        self.token_entry.grid(row=0, column=1, sticky=tk.EW, padx=(6, 4), pady=3)

        self.show_token_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            frame,
            text="Show",
            variable=self.show_token_var,
            command=self._toggle_token_visibility,
        ).grid(row=0, column=2, sticky=tk.W)

        ttk.Label(frame, text="Admin Chat ID:").grid(row=1, column=0, sticky=tk.W, pady=3)
        self.admin_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.admin_var, width=22).grid(
            row=1, column=1, columnspan=2, sticky=tk.EW, padx=(6, 0), pady=3
        )

        self.env_hint_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.env_hint_var, foreground="#D97706").grid(
            row=2, column=0, columnspan=3, sticky=tk.W
        )

        ttk.Label(frame, text="Extra Recipients (Chat ID / Name):").grid(
            row=3, column=0, columnspan=3, sticky=tk.W, pady=(6, 2)
        )
        self._recipients_box = ttk.Frame(frame)
        self._recipients_box.grid(row=4, column=0, columnspan=3, sticky=tk.EW)

        rec_btns = ttk.Frame(frame)
        rec_btns.grid(row=5, column=0, columnspan=3, sticky=tk.W, pady=(4, 0))
        ttk.Button(rec_btns, text="+ Add Recipient", command=self._add_recipient_row).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        self.btn_test_tg = ttk.Button(
            rec_btns, text="Test Telegram", command=self._test_telegram_async
        )
        self.btn_test_tg.pack(side=tk.LEFT)

        frame.columnconfigure(1, weight=1)

    def _build_locations_section(self, parent: ttk.Frame) -> None:
        frame = ttk.LabelFrame(parent, text="Locations (Magis Real Estate)", padding=8)
        frame.pack(fill=tk.X, pady=(0, 8))

        self.all_locations_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            frame,
            text="Watch all cities offered by Magis (everywhere)",
            variable=self.all_locations_var,
            command=self._on_all_locations_toggle,
        ).pack(anchor=tk.W, pady=(0, 4))

        self.cities_status_var = tk.StringVar(value="Discovering cities from magisrealestate.com...")
        ttk.Label(frame, textvariable=self.cities_status_var, foreground="#71717A").pack(
            anchor=tk.W, pady=(0, 4)
        )

        self._cities_box = ttk.Frame(frame)
        self._cities_box.pack(fill=tk.X, pady=(0, 6))

        custom_row = ttk.Frame(frame)
        custom_row.pack(fill=tk.X)
        self.custom_city_var = tk.StringVar()
        ttk.Entry(custom_row, textvariable=self.custom_city_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4)
        )
        ttk.Button(custom_row, text="Add City", command=self._add_custom_city).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        self.btn_refresh_cities = ttk.Button(
            custom_row, text="Refresh", command=self._refresh_cities_async
        )
        self.btn_refresh_cities.pack(side=tk.LEFT)

    def _build_filters_section(self, parent: ttk.Frame) -> None:
        frame = ttk.LabelFrame(parent, text="Schedule & Optional Filters", padding=8)
        frame.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(frame, text=f"Check Interval (s, min {MIN_CHECK_INTERVAL}):").grid(
            row=0, column=0, sticky=tk.W, pady=3
        )
        self.interval_var = tk.StringVar(value="60")
        ttk.Entry(frame, textvariable=self.interval_var, width=10).grid(
            row=0, column=1, sticky=tk.W, padx=(6, 0), pady=3
        )

        ttk.Label(frame, text="Max Price (€/month):").grid(row=1, column=0, sticky=tk.W, pady=3)
        self.max_price_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.max_price_var, width=12).grid(
            row=1, column=1, sticky=tk.W, padx=(6, 0), pady=3
        )

        ttk.Label(frame, text="Min Size (m²):").grid(row=2, column=0, sticky=tk.W, pady=3)
        self.min_size_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.min_size_var, width=12).grid(
            row=2, column=1, sticky=tk.W, padx=(6, 0), pady=3
        )

        ttk.Label(frame, text="Exclude Title Keywords:").grid(row=3, column=0, sticky=tk.W, pady=3)
        self.exclude_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.exclude_var, width=22).grid(
            row=3, column=1, sticky=tk.EW, padx=(6, 0), pady=3
        )
        ttk.Label(
            frame,
            text="Comma-separated (optional, empty by default).",
            foreground="#71717A",
        ).grid(row=4, column=0, columnspan=2, sticky=tk.W)

        frame.columnconfigure(1, weight=1)

    def _build_controls_section(self, parent: ttk.Frame) -> None:
        frame = ttk.Frame(parent, padding=(0, 4))
        frame.pack(fill=tk.X)

        row1 = ttk.Frame(frame)
        row1.pack(fill=tk.X, pady=(0, 6))
        self.btn_start = ttk.Button(row1, text="Start", command=self._start_monitor)
        self.btn_start.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 4))
        self.btn_stop = ttk.Button(
            row1, text="Stop", command=self._stop_monitor, state=tk.DISABLED
        )
        self.btn_stop.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(4, 0))

        row2 = ttk.Frame(frame)
        row2.pack(fill=tk.X)
        ttk.Button(row2, text="Save Settings", command=self._save_settings).pack(
            side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 4)
        )
        self.btn_check_now = ttk.Button(row2, text="Check Now", command=self._check_now_async)
        self.btn_check_now.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=4)
        self.btn_updates = ttk.Button(
            row2, text="Check Updates", command=self._check_updates_async
        )
        self.btn_updates.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(4, 0))

    # ── UI Helpers (UI thread only) ───────────────────────────────────────

    def _toggle_token_visibility(self) -> None:
        self.token_entry.configure(show="" if self.show_token_var.get() else "•")

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state="disabled")

    def _append_log(self, line: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert(tk.END, line + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state="disabled")

    def _add_recipient_row(self, chat_id: str = "", name: str = "") -> None:
        row_frame = ttk.Frame(self._recipients_box)
        row_frame.pack(fill=tk.X, pady=2)
        id_var = tk.StringVar(value=chat_id)
        name_var = tk.StringVar(value=name)
        ttk.Entry(row_frame, textvariable=id_var, width=16).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Entry(row_frame, textvariable=name_var, width=16).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4)
        )

        def _remove(rf: ttk.Frame = row_frame) -> None:
            rf.destroy()
            self._recipient_rows = [r for r in self._recipient_rows if r[2] is not rf]

        ttk.Button(row_frame, text="✕", width=3, command=_remove).pack(side=tk.LEFT)
        self._recipient_rows.append((id_var, name_var, row_frame))

    def _rebuild_city_checkboxes(self, cities: list[str], selected: set[str]) -> None:
        for child in self._cities_box.winfo_children():
            child.destroy()
        self._city_vars.clear()

        ordered: list[str] = []
        seen_lower: set[str] = set()
        for city in list(cities) + sorted(selected):
            cleaned = city.strip()
            if cleaned and cleaned.lower() not in seen_lower:
                seen_lower.add(cleaned.lower())
                ordered.append(cleaned)

        selected_lower = {s.lower() for s in selected}
        state = tk.DISABLED if self.all_locations_var.get() else tk.NORMAL
        for idx, city in enumerate(ordered):
            var = tk.BooleanVar(value=(city.lower() in selected_lower))
            self._city_vars[city] = var
            label = city
            if self._discovered_cities and city.lower() not in {
                c.lower() for c in self._discovered_cities
            }:
                label = f"{city} (custom)"
            cb = ttk.Checkbutton(self._cities_box, text=label, variable=var, state=state)
            cb.grid(row=idx // 2, column=idx % 2, sticky=tk.W, padx=(0, 12), pady=1)

    def _on_all_locations_toggle(self) -> None:
        state = tk.DISABLED if self.all_locations_var.get() else tk.NORMAL
        for child in self._cities_box.winfo_children():
            if isinstance(child, ttk.Checkbutton):
                child.configure(state=state)

    def _add_custom_city(self) -> None:
        city = self.custom_city_var.get().strip()
        if not city:
            return
        self.custom_city_var.set("")
        current_selected = {name for name, var in self._city_vars.items() if var.get()}
        current_selected.add(city)
        self._rebuild_city_checkboxes(self._discovered_cities, current_selected)
        if self._discovered_cities and city.lower() not in {
            c.lower() for c in self._discovered_cities
        }:
            logger.warning(
                "City '%s' is not listed on magisrealestate.com today — added anyway.",
                city,
            )

    def _populate_from_config(self, cfg: Config) -> None:
        self.token_var.set(cfg.telegram_token)
        self.admin_var.set(cfg.admin_chat_id)

        hints: list[str] = []
        if cfg.token_from_env:
            hints.append("Token overridden by MAGISBOT_TELEGRAM_TOKEN (not saved to disk)")
        if cfg.admin_from_env:
            hints.append("Admin ID overridden by MAGISBOT_ADMIN_CHAT_ID (not saved to disk)")
        self.env_hint_var.set(" · ".join(hints))

        for _, _, rf in self._recipient_rows:
            rf.destroy()
        self._recipient_rows.clear()
        for rec in cfg.recipients:
            self._add_recipient_row(rec.id, rec.name)

        self.all_locations_var.set(cfg.all_locations)
        self._rebuild_city_checkboxes(self._discovered_cities, set(cfg.locations))

        self.interval_var.set(str(cfg.check_interval))
        self.max_price_var.set("" if cfg.max_price is None else str(cfg.max_price))
        self.min_size_var.set("" if cfg.min_size is None else str(cfg.min_size))
        self.exclude_var.set(", ".join(cfg.excluded_keywords))

    def _build_config_from_ui(self) -> Config:
        token = self.token_var.get().strip()
        admin_id = self.admin_var.get().strip()
        self._redactor.add_secret(token)

        try:
            interval = int(self.interval_var.get().strip())
        except ValueError as exc:
            raise ConfigError("Check interval must be an integer number of seconds.") from exc

        max_price_raw = self.max_price_var.get().strip()
        min_size_raw = self.min_size_var.get().strip()
        try:
            max_price = float(max_price_raw) if max_price_raw else None
        except ValueError as exc:
            raise ConfigError("Max price must be a number (or blank).") from exc
        try:
            min_size = float(min_size_raw) if min_size_raw else None
        except ValueError as exc:
            raise ConfigError("Min size must be a number (or blank).") from exc

        recipients = [
            Recipient(id=id_var.get().strip(), name=name_var.get().strip())
            for id_var, name_var, _ in self._recipient_rows
            if id_var.get().strip()
        ]
        locations = [name for name, var in self._city_vars.items() if var.get()]
        excluded = [kw.strip() for kw in self.exclude_var.get().split(",") if kw.strip()]

        return Config(
            telegram_token=token,
            admin_chat_id=admin_id,
            recipients=recipients,
            locations=locations,
            all_locations=bool(self.all_locations_var.get()),
            check_interval=interval,
            max_price=max_price,
            min_size=min_size,
            excluded_keywords=excluded,
            _token_from_env=self._config._token_from_env,
            _admin_from_env=self._config._admin_from_env,
            _disk_telegram_token=self._config._disk_telegram_token,
            _disk_admin_chat_id=self._config._disk_admin_chat_id,
        )

    def _save_settings(self, *, silent: bool = False) -> Config | None:
        try:
            cfg = self._build_config_from_ui()
            cfg.validate(require_telegram=False, require_locations=False)
            save_config(cfg, self.config_path)
            self._config = cfg
        except (ConfigError, OSError) as exc:
            messagebox.showerror("Invalid Settings", str(exc))
            return None
        logger.info("Settings saved to %s.", self.config_path)
        if not silent:
            messagebox.showinfo("Settings Saved", f"Saved configuration to:\n{self.config_path}")
        return cfg

    # ── Background Actions (all network off UI thread) ────────────────────

    def _refresh_cities_async(self) -> None:
        self.btn_refresh_cities.configure(state=tk.DISABLED)
        self.cities_status_var.set("Discovering cities from magisrealestate.com...")

        def _worker() -> None:
            try:
                cities = MagisClient().discover_locations()
                self.root.after(0, lambda c=cities: self._on_cities_loaded(c, None))
            except MagisError as exc:
                msg = str(exc)
                self.root.after(0, lambda m=msg: self._on_cities_loaded([], m))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_cities_loaded(self, cities: list[str], error: str | None) -> None:
        self.btn_refresh_cities.configure(state=tk.NORMAL)
        if error:
            self.cities_status_var.set("Could not load live cities (you can still add manually).")
            logger.warning("City discovery failed: %s", error)
            return
        self._discovered_cities = cities
        current_selected = {name for name, var in self._city_vars.items() if var.get()}
        if not current_selected:
            current_selected = set(self._config.locations)
        self._rebuild_city_checkboxes(cities, current_selected)
        self.cities_status_var.set(f"{len(cities)} cities currently listed on Magis Real Estate.")

    def _test_telegram_async(self) -> None:
        try:
            cfg = self._build_config_from_ui()
            cfg.validate(require_telegram=True, require_locations=False)
        except ConfigError as exc:
            messagebox.showerror("Telegram Config Missing", str(exc))
            return

        self.btn_test_tg.configure(state=tk.DISABLED)
        logger.info("Sending Telegram test message to chat %s...", cfg.admin_chat_id)

        def _worker() -> None:
            tg = TelegramClient(cfg.telegram_token)
            res = tg.send_test_message(cfg.admin_chat_id, location_summary=cfg.location_summary())
            self.root.after(0, lambda r=res: self._on_test_telegram_done(r.ok, r.error))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_test_telegram_done(self, ok: bool, error: str) -> None:
        self.btn_test_tg.configure(state=tk.NORMAL)
        if ok:
            logger.info("Telegram test message delivered successfully.")
            messagebox.showinfo("Telegram Test", "Test message sent successfully!")
        else:
            logger.error("Telegram test failed: %s", error)
            messagebox.showerror("Telegram Test Failed", error or "Unknown Telegram error.")

    def _check_now_async(self) -> None:
        try:
            cfg = self._build_config_from_ui()
            cfg.validate(require_telegram=False, require_locations=True)
        except ConfigError as exc:
            messagebox.showerror("Location Required", str(exc))
            return

        self.btn_check_now.configure(state=tk.DISABLED)
        logger.info("Checking Magis Real Estate (%s)...", cfg.location_summary())

        def _worker() -> None:
            try:
                listings = MagisClient().fetch_listings(
                    locations=cfg.locations,
                    all_locations=cfg.all_locations,
                    only_available=True,
                )
                matched = filter_listings(
                    listings,
                    max_price=cfg.max_price,
                    min_size=cfg.min_size,
                    excluded_keywords=cfg.excluded_keywords,
                )
                total_count = len(listings)
                self.root.after(
                    0, lambda m=matched, total=total_count: self._on_check_now_done(m, total, None)
                )
            except MagisError as exc:
                err = str(exc)
                self.root.after(0, lambda e=err: self._on_check_now_done([], 0, e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_check_now_done(self, matched: list, total: int, error: str | None) -> None:
        self.btn_check_now.configure(state=tk.NORMAL)
        if error:
            logger.error("Check failed: %s", error)
            return
        logger.info("Check complete: %d matching listing(s) out of %d fetched.", len(matched), total)
        for item in matched:
            size_part = f" | {item.size_text}" if item.size_text else ""
            logger.info("  • %s (%s) — %s%s — %s", item.title, item.city or "?", item.price_text, size_part, item.url)

    def _check_updates_async(self) -> None:
        self.btn_updates.configure(state=tk.DISABLED)
        logger.info("Checking GitHub releases for updates...")

        def _worker() -> None:
            try:
                result = check_latest_release()
                self.root.after(0, lambda r=result: self._on_updates_done(r, None))
            except Exception as exc:
                err = str(exc)
                self.root.after(0, lambda e=err: self._on_updates_done(None, e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_updates_done(self, result: tuple[str, str] | None, error: str | None) -> None:
        self.btn_updates.configure(state=tk.NORMAL)
        if error:
            logger.warning("Update check failed: %s", error)
            messagebox.showwarning("Update Check", f"Could not check for updates:\n{error}")
            return
        if result is None:
            logger.info("You are running the latest version (v%s).", __version__)
            messagebox.showinfo("Up to Date", f"Magis Housing Bot v{__version__} is up to date.")
            return
        version, url = result
        logger.info("New version available: v%s (%s)", version, url)
        if messagebox.askyesno(
            "Update Available",
            f"Version v{version} is available (you are on v{__version__}).\n\n"
            "Open the GitHub Releases page in your browser?",
        ):
            webbrowser.open(url)

    # ── Monitor Start / Stop ──────────────────────────────────────────────

    def _is_running(self) -> bool:
        return self._monitor_thread is not None and self._monitor_thread.is_alive()

    def _start_monitor(self) -> None:
        if self._is_running():
            return
        cfg = self._save_settings(silent=True)
        if cfg is None:
            return
        try:
            cfg.validate(require_telegram=True, require_locations=True)
        except ConfigError as exc:
            messagebox.showerror("Cannot Start Monitor", str(exc))
            return

        store = StateStore(state_path_for_config(self.config_path))
        self._monitor = MagisMonitor(cfg, state_store=store)
        self._monitor_thread = threading.Thread(target=self._run_monitor_thread, daemon=True)
        self._monitor_thread.start()
        self._update_running_state()

    def _run_monitor_thread(self) -> None:
        assert self._monitor is not None
        try:
            self._monitor.run()
        except Exception as exc:
            logger.error("Monitor stopped unexpectedly: %s", exc)
        finally:
            self.root.after(0, self._update_running_state)

    def _stop_monitor(self) -> None:
        if self._monitor is not None:
            self._monitor.stop()
        self._update_running_state()

    def _update_running_state(self) -> None:
        if self._is_running():
            self.btn_start.configure(state=tk.DISABLED)
            self.btn_stop.configure(state=tk.NORMAL)
            self.status_badge.configure(text="RUNNING", bg="#16A34A")
        else:
            self.btn_start.configure(state=tk.NORMAL)
            self.btn_stop.configure(state=tk.DISABLED)
            self.status_badge.configure(text="STOPPED", bg="#3F3F46")

    def _poll_ui(self) -> None:
        self._update_running_state()
        while True:
            try:
                line = self._log_queue.get_nowait()
            except queue.Empty:
                break
            self._append_log(line)
        self.root.after(250, self._poll_ui)

    # ── Optional System Tray (Windows / Linux only) ───────────────────────

    def _setup_optional_tray(self) -> None:
        if sys.platform == "darwin":
            return
        try:
            import pystray
            from PIL import Image, ImageDraw
        except ImportError:
            return

        image = Image.new("RGB", (64, 64), color=(24, 24, 27))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((10, 10, 54, 54), radius=10, fill=(249, 115, 22))

        menu = pystray.Menu(
            pystray.MenuItem("Show Window", lambda _i, _m: self.root.after(0, self.root.deiconify)),
            pystray.MenuItem("Quit", lambda _i, _m: self.root.after(0, self._quit_app)),
        )
        self._tray_icon = pystray.Icon("magisbot", image, "Magis Housing Bot", menu)
        threading.Thread(target=self._tray_icon.run, daemon=True).start()

    def _on_close(self) -> None:
        if self._tray_icon is not None and self._is_running():
            self.root.withdraw()
            return
        self._quit_app()

    def _quit_app(self) -> None:
        if self._monitor is not None:
            self._monitor.stop()
        if self._tray_icon is not None:
            with contextlib.suppress(Exception):
                self._tray_icon.stop()
        logging.getLogger("magisbot").removeHandler(self._queue_handler)
        self.root.destroy()


def launch_gui(*, config_path: Path | None = None, verbose: bool = False) -> int:
    """Create and run the tkinter GUI event loop."""
    root = tk.Tk()
    MagisBotWindow(root, config_path=config_path or default_config_path(), verbose=verbose)
    root.mainloop()
    return 0
