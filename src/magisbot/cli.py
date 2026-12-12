"""Command-line interface for Magis Housing Bot."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import signal
import sys
from collections.abc import Sequence
from pathlib import Path

from magisbot import __version__
from magisbot.config import (
    DEFAULT_CHECK_INTERVAL,
    MIN_CHECK_INTERVAL,
    Config,
    ConfigError,
    default_config_path,
    load_config,
    save_config,
    state_path_for_config,
)
from magisbot.monitor import MagisMonitor
from magisbot.source import Listing, MagisClient, MagisError, filter_listings
from magisbot.state import StateStore
from magisbot.telegram import TelegramClient, TelegramError, TokenRedactingFilter


def configure_logging(*, verbose: bool = False, secrets_to_hide: Sequence[str] = ()) -> TokenRedactingFilter:
    """Configure root logging with mandatory token redaction."""
    level = logging.DEBUG if verbose else logging.INFO
    redactor = TokenRedactingFilter(secrets_to_hide)

    root = logging.getLogger()
    root.setLevel(level)
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%H:%M:%S")
        )
        root.addHandler(handler)

    for handler in root.handlers:
        handler.addFilter(redactor)
    root.addFilter(redactor)

    # Keep third-party HTTP debug noise down unless verbose.
    if not verbose:
        logging.getLogger("urllib3").setLevel(logging.WARNING)
        logging.getLogger("requests").setLevel(logging.WARNING)
    return redactor


def _print_error(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)


def _print_warning(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)


def _warn_unlisted_locations(
    requested: Sequence[str],
    discovered: Sequence[str],
) -> None:
    known_lower = {c.lower() for c in discovered}
    for city in requested:
        if city.strip() and city.strip().lower() not in known_lower:
            _print_warning(
                f"'{city}' is not listed on magisrealestate.com/for-rent today "
                f"(currently listed: {', '.join(discovered)}). "
                "Keeping it anyway in case Magis adds homes there."
            )


def _format_listing_line(item: Listing) -> str:
    parts = [item.title]
    if item.address:
        parts.append(item.address)
    elif item.city:
        parts.append(item.city)
    parts.append(item.price_text)
    if item.size_text:
        parts.append(item.size_text)
    if not item.is_available:
        parts.append("[Not available]")
    return f"- {' | '.join(parts)}\n  {item.url}"


def _cmd_locations(args: argparse.Namespace) -> int:
    client = MagisClient()
    try:
        cities = client.discover_locations()
    except MagisError as exc:
        _print_error(str(exc))
        return 1

    if args.json:
        print(json.dumps({"site": "magisrealestate.com", "locations": cities}, indent=2))
        return 0

    print(f"Locations currently offered on magisrealestate.com ({len(cities)}):")
    for city in cities:
        print(f"  - {city}")
    return 0


def _cmd_check(args: argparse.Namespace, config_path: Path) -> int:
    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        _print_error(str(exc))
        return 2

    all_locations = bool(args.everywhere) or (not args.city and cfg.all_locations)
    locations = list(args.city) if args.city else list(cfg.locations)

    if not all_locations and not locations:
        _print_error(
            "No locations specified. Pass --city CITY (repeatable), --everywhere, "
            "or configure locations with 'magisbot init'."
        )
        return 2

    max_price = args.max_price if args.max_price is not None else cfg.max_price
    min_size = args.min_size if args.min_size is not None else cfg.min_size
    excluded = list(args.exclude) if args.exclude else list(cfg.excluded_keywords)

    if max_price is not None and max_price <= 0:
        _print_error("--max-price must be greater than 0.")
        return 2
    if min_size is not None and min_size < 0:
        _print_error("--min-size must be 0 or greater.")
        return 2

    client = MagisClient()
    if not all_locations:
        try:
            discovered = client.discover_locations()
            _warn_unlisted_locations(locations, discovered)
        except MagisError:
            # Do not block check if discovery itself fails before the listing fetch.
            pass

    try:
        raw_listings = client.fetch_listings(
            locations=locations,
            all_locations=all_locations,
            only_available=not args.include_unavailable,
        )
    except MagisError as exc:
        _print_error(str(exc))
        return 1

    matched = filter_listings(
        raw_listings,
        max_price=max_price,
        min_size=min_size,
        excluded_keywords=excluded,
        include_unavailable=bool(args.include_unavailable),
    )

    if args.json:
        print(json.dumps([item.to_dict() for item in matched], indent=2, ensure_ascii=False))
        return 0

    scope_desc = "all cities on Magis" if all_locations else ", ".join(locations)
    print(f"Magis Real Estate ({scope_desc}): {len(matched)} matching listing(s) (of {len(raw_listings)} fetched)")
    for item in matched:
        print(_format_listing_line(item))
    return 0


def _cmd_test_telegram(config_path: Path, *, verbose: bool) -> int:
    try:
        cfg = load_config(config_path)
        cfg.validate(require_telegram=True, require_locations=False)
    except ConfigError as exc:
        _print_error(str(exc))
        return 2

    configure_logging(verbose=verbose, secrets_to_hide=[cfg.telegram_token])
    tg = TelegramClient(cfg.telegram_token)
    result = tg.send_test_message(cfg.admin_chat_id, location_summary=cfg.location_summary())
    if result.ok:
        print(f"Test message delivered to chat ID {cfg.admin_chat_id}.")
        return 0
    _print_error(f"Telegram test failed: {result.error}")
    return 1


def _cmd_run(config_path: Path, *, verbose: bool) -> int:
    try:
        cfg = load_config(config_path)
        cfg.validate(require_telegram=True, require_locations=True)
    except ConfigError as exc:
        _print_error(str(exc))
        return 2

    configure_logging(verbose=verbose, secrets_to_hide=[cfg.telegram_token])
    store = StateStore(state_path_for_config(config_path))
    monitor = MagisMonitor(cfg, state_store=store)

    def _handle_signal(_signum: int, _frame: object) -> None:
        monitor.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        monitor.run()
    except KeyboardInterrupt:
        monitor.stop()
        return 130
    return 0


def _prompt_optional_float(prompt: str, current: float | None) -> float | None:
    default_hint = f" [{current}]" if current is not None else " [none]"
    while True:
        raw = input(f"{prompt}{default_hint}: ").strip()
        if not raw:
            return current
        if raw.lower() in ("none", "clear", "-"):
            return None
        try:
            return float(raw)
        except ValueError:
            print("Please enter a valid number (or leave blank for none).")


def _cmd_init(config_path: Path) -> int:
    print(f"Magis Housing Bot v{__version__} — Interactive Setup")
    print(f"Config file: {config_path}\n")

    try:
        existing = load_config(config_path)
    except ConfigError:
        existing = Config()

    # 1. Telegram bot token (hidden input)
    token_hint = " (press Enter to keep existing)" if existing.telegram_token else ""
    token = getpass.getpass(f"Telegram bot token{token_hint}: ").strip()
    if not token:
        token = existing.telegram_token
    if not token:
        _print_error("A Telegram bot token is required. Create one via @BotFather on Telegram.")
        return 2

    # 2. Admin chat ID (manual or detect via /start)
    admin_hint = f" [{existing.admin_chat_id}]" if existing.admin_chat_id else ""
    print("\nEnter your Telegram Chat ID, or type 'detect' to find it by sending /start to your bot.")
    admin_raw = input(f"Admin Chat ID{admin_hint}: ").strip()
    if admin_raw.lower() == "detect":
        print("Send /start to your bot on Telegram within the next 30 seconds...")
        tg = TelegramClient(token)
        try:
            detected = tg.detect_chat_id(timeout_seconds=30)
        except TelegramError as exc:
            _print_error(str(exc))
            return 1
        if not detected:
            _print_error("No /start message received within 30 seconds. Run 'magisbot init' again.")
            return 1
        admin_chat_id, sender_name = detected
        answer = input(f"Found {sender_name} (Chat ID {admin_chat_id}). Is this you? [y/N]: ")
        if answer.strip().lower() not in ("y", "yes"):
            _print_error("Not saved. Run 'magisbot init' again, or type your Chat ID yourself.")
            return 1
    elif admin_raw:
        admin_chat_id = admin_raw
    else:
        admin_chat_id = existing.admin_chat_id

    if not admin_chat_id:
        _print_error("An admin Chat ID is required.")
        return 2

    # 3. Live location discovery
    print("\nDiscovering locations currently offered on magisrealestate.com...")
    discovered: list[str] = []
    try:
        discovered = MagisClient().discover_locations()
    except MagisError as exc:
        _print_warning(f"Live location discovery failed ({exc}). You can still type city names manually.")

    if discovered:
        print("Available locations today:")
        for idx, city in enumerate(discovered, start=1):
            print(f"  {idx}. {city}")
        print("  all — Watch all cities on Magis (everywhere)")

    print(
        "\nChoose cities by number or name (comma-separated, e.g. '1,3' or 'Tilburg, Eindhoven'), "
        "or type 'all' for everywhere:"
    )
    selected_locations: list[str] = []
    all_locations = False
    while True:
        loc_raw = input("Locations: ").strip()
        if not loc_raw:
            print("Please pick at least one city or type 'all'.")
            continue
        if loc_raw.lower() in ("all", "everywhere", "*"):
            all_locations = True
            selected_locations = []
            break

        chosen: list[str] = []
        for token_part in loc_raw.split(","):
            part = token_part.strip()
            if not part:
                continue
            if part.isdigit() and discovered:
                idx = int(part)
                if 1 <= idx <= len(discovered):
                    chosen.append(discovered[idx - 1])
                    continue
                print(f"Ignoring out-of-range number: {part}")
                continue
            chosen.append(part)

        if chosen:
            # Deduplicate preserving order
            dedup: list[str] = []
            seen: set[str] = set()
            for c in chosen:
                if c.lower() not in seen:
                    seen.add(c.lower())
                    dedup.append(c)
            selected_locations = dedup
            if discovered:
                _warn_unlisted_locations(selected_locations, discovered)
            break
        print("Please enter at least one city name, number, or 'all'.")

    # 4. Check interval
    default_interval = max(MIN_CHECK_INTERVAL, existing.check_interval or DEFAULT_CHECK_INTERVAL)
    while True:
        raw_int = input(f"\nCheck interval in seconds (min {MIN_CHECK_INTERVAL}) [{default_interval}]: ").strip()
        if not raw_int:
            interval = default_interval
            break
        try:
            interval = int(raw_int)
            if interval < MIN_CHECK_INTERVAL:
                print(f"Interval must be at least {MIN_CHECK_INTERVAL} seconds.")
                continue
            break
        except ValueError:
            print("Please enter a whole number of seconds.")

    # 5. Optional filters
    print("\nOptional filters (press Enter to leave disabled):")
    max_price = _prompt_optional_float("Maximum monthly rent in EUR", existing.max_price)
    min_size = _prompt_optional_float("Minimum size in m²", existing.min_size)
    kw_default = ", ".join(existing.excluded_keywords)
    kw_raw = input(
        f"Excluded title keywords, comma-separated [{kw_default or 'none'}]: "
    ).strip()
    if kw_raw.lower() in ("none", "clear", "-"):
        excluded_keywords: list[str] = []
    elif kw_raw:
        excluded_keywords = [k.strip() for k in kw_raw.split(",") if k.strip()]
    else:
        excluded_keywords = list(existing.excluded_keywords)

    recipients = list(existing.recipients)  # the admin always receives alerts too

    new_cfg = Config(
        telegram_token=token,
        admin_chat_id=admin_chat_id,
        recipients=recipients,
        locations=selected_locations,
        all_locations=all_locations,
        check_interval=interval,
        max_price=max_price,
        min_size=min_size,
        excluded_keywords=excluded_keywords,
        # Lets save_config() keep values that came from the environment out of the file.
        _token_from_env=existing._token_from_env,
        _admin_from_env=existing._admin_from_env,
        _disk_telegram_token=existing._disk_telegram_token,
        _disk_admin_chat_id=existing._disk_admin_chat_id,
    )
    try:
        new_cfg.validate(require_telegram=True, require_locations=True)
        saved_path = save_config(new_cfg, config_path)
    except (ConfigError, OSError) as exc:
        _print_error(str(exc))
        return 2

    print(f"\nConfiguration saved to {saved_path}")
    print("Next steps:")
    print("  magisbot check          # test scraping without sending messages")
    print("  magisbot test-telegram  # verify your Telegram bot connection")
    print("  magisbot run            # start monitoring")
    return 0


def _cmd_gui(config_path: Path, *, verbose: bool) -> int:
    try:
        from magisbot.gui import launch_gui
    except ImportError as exc:
        _print_error(f"Could not start GUI (tkinter is required): {exc}")
        return 1
    return launch_gui(config_path=config_path, verbose=verbose)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="magisbot",
        description="Monitor Magis Real Estate (magisrealestate.com/for-rent) and send Telegram alerts.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to config.json (defaults to your OS per-user config directory).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    sub = parser.add_subparsers(dest="command")

    sub.add_parser("init", help="Interactive setup wizard for Telegram and cities.")

    loc_p = sub.add_parser("locations", help="List cities currently offered on Magis Real Estate.")
    loc_p.add_argument("--json", action="store_true", help="Output locations as JSON.")

    chk_p = sub.add_parser(
        "check",
        help="Run one fetch, print matching listings, send nothing, change no state.",
    )
    chk_p.add_argument(
        "--city",
        action="append",
        default=[],
        help="City to check (repeatable, e.g. --city Tilburg --city Eindhoven).",
    )
    chk_p.add_argument(
        "--everywhere",
        action="store_true",
        help="Check all cities currently offered on Magis Real Estate.",
    )
    chk_p.add_argument("--max-price", type=float, default=None, help="Maximum monthly rent in EUR.")
    chk_p.add_argument("--min-size", type=float, default=None, help="Minimum floor area in m².")
    chk_p.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Exclude listings whose title contains this keyword (repeatable).",
    )
    chk_p.add_argument(
        "--include-unavailable",
        action="store_true",
        help="Include unavailable/rented listings in the output.",
    )
    chk_p.add_argument("--json", action="store_true", help="Output matching listings as JSON.")

    sub.add_parser("test-telegram", help="Send one test message to your configured admin chat ID.")
    sub.add_parser("run", help="Start monitoring Magis Real Estate until Ctrl+C.")
    sub.add_parser("gui", help="Open the desktop control panel window.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)

    # Default to GUI when running as a frozen executable with no CLI arguments.
    if not raw_args and getattr(sys, "frozen", False):
        raw_args = ["gui"]

    parser = build_parser()
    try:
        args = parser.parse_args(raw_args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if not args.command:
        parser.print_help()
        return 0

    config_path = (args.config or default_config_path()).expanduser()

    if args.command == "locations":
        return _cmd_locations(args)
    if args.command == "check":
        return _cmd_check(args, config_path)
    if args.command == "test-telegram":
        return _cmd_test_telegram(config_path, verbose=args.verbose)
    if args.command == "run":
        return _cmd_run(config_path, verbose=args.verbose)
    if args.command == "init":
        return _cmd_init(config_path)
    if args.command == "gui":
        return _cmd_gui(config_path, verbose=args.verbose)

    parser.print_help()
    return 2
