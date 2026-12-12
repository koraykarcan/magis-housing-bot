"""Telegram Bot API client with token redaction, HTML escaping, and rate-limit handling."""

from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

import requests

from magisbot.source import Listing, is_safe_magis_url

logger = logging.getLogger("magisbot.telegram")

TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_TIMEOUT = 15
MAX_MESSAGE_LENGTH = 4096
MAX_RETRY_AFTER_SECONDS = 60.0
MAX_SEND_ATTEMPTS = 3

# Rate limits for /start notifications from unknown users.
START_USER_COOLDOWN_SECONDS = 600.0  # 10 minutes per chat_id
START_GLOBAL_WINDOW_SECONDS = 300.0  # 5 minutes global window
START_GLOBAL_MAX_ALERTS = 5

_TELEGRAM_TOKEN_RE = re.compile(r"\b\d{6,}(?::|%3[Aa])[A-Za-z0-9_-]{20,}")
_BOT_PATH_TOKEN_RE = re.compile(r"/bot\d{6,}(?::|%3[Aa])[A-Za-z0-9_-]{10,}")


def _secret_variants(secret: str) -> list[str]:
    """The secret itself, its URL-encoded forms, and the part after the colon of a bot token."""
    variants = {secret, quote(secret, safe=""), quote(secret, safe="").replace("%3A", "%3a")}
    _, _, tail = secret.partition(":")
    if len(tail) >= 10:
        variants.add(tail)
    return sorted(variants, key=len, reverse=True)


def redact_secrets(text: str, secrets_to_hide: Iterable[str] = ()) -> str:
    """Scrub Telegram bot tokens from any text before logging, alerting, or display."""
    if not text:
        return text
    result = text
    for secret in secrets_to_hide:
        s = (secret or "").strip()
        if s and len(s) >= 6:
            for variant in _secret_variants(s):
                result = result.replace(variant, "<REDACTED>")
    result = _BOT_PATH_TOKEN_RE.sub("/bot<REDACTED>", result)
    result = _TELEGRAM_TOKEN_RE.sub("<REDACTED>", result)
    return result


class TokenRedactingFilter(logging.Filter):
    """Logging filter that strips Telegram bot tokens from log messages and tracebacks."""

    def __init__(self, secrets_to_hide: Iterable[str] = ()) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._secrets: set[str] = {s.strip() for s in secrets_to_hide if s and s.strip()}

    def add_secret(self, secret: str) -> None:
        s = (secret or "").strip()
        if s:
            with self._lock:
                self._secrets.add(s)

    def _current_secrets(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        secrets_snapshot = self._current_secrets()
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        redacted = redact_secrets(rendered, secrets_snapshot)
        if redacted != rendered or record.args:
            record.msg = redacted
            record.args = ()
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text, secrets_snapshot)
        if record.exc_info and record.exc_info[1] is not None:
            # Render and redact exception text so the formatter never emits raw token URLs.
            import traceback

            tb = "".join(traceback.format_exception(*record.exc_info))
            record.exc_text = redact_secrets(tb, secrets_snapshot)
            record.exc_info = None
        return True


class TelegramError(RuntimeError):
    """Raised when a Telegram API call fails (always token-redacted)."""


@dataclass(frozen=True)
class SendResult:
    """Outcome of a single sendMessage call."""

    chat_id: str
    ok: bool
    permanent_error: bool = False
    error: str = ""


def _truncate_field(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def format_listing_message(listing: Listing, *, found_at: datetime | None = None) -> str:
    """Format a listing as safe Telegram HTML strictly under 4096 characters."""
    timestamp = (found_at or datetime.now()).strftime("%Y-%m-%d %H:%M")

    title = html.escape(_truncate_field(listing.title, 250), quote=True)
    price = html.escape(_truncate_field(listing.price_text or "Price not listed", 120), quote=True)
    lines = [
        "<b>New Listing — Magis Real Estate</b>",
        "",
        f"<b>Title:</b> {title}",
    ]
    if listing.address:
        addr = html.escape(_truncate_field(listing.address, 200), quote=True)
        lines.append(f"<b>Location:</b> {addr}")
    elif listing.city:
        city = html.escape(_truncate_field(listing.city, 120), quote=True)
        lines.append(f"<b>City:</b> {city}")

    lines.append(f"<b>Price:</b> {price}")
    if listing.service_costs:
        sc = html.escape(_truncate_field(listing.service_costs, 200), quote=True)
        lines.append(f"<b>Additional costs:</b> {sc}")
    if listing.size_text:
        size = html.escape(_truncate_field(listing.size_text, 80), quote=True)
        lines.append(f"<b>Size:</b> {size}")
    if listing.availability_text and listing.availability_text.lower() != "available":
        avail = html.escape(_truncate_field(listing.availability_text, 80), quote=True)
        lines.append(f"<b>Availability:</b> {avail}")

    if is_safe_magis_url(listing.url):
        safe_url = html.escape(listing.url, quote=True)
        lines.append(f'<b>Link:</b> <a href="{safe_url}">View on Magis Real Estate</a>')

    lines.append("")
    lines.append(f"Found: {html.escape(timestamp, quote=True)}")
    return ensure_message_limit("\n".join(lines))


def ensure_message_limit(message: str, limit: int = MAX_MESSAGE_LENGTH) -> str:
    """Ensure an HTML Telegram message never exceeds ``limit`` characters."""
    if len(message) <= limit:
        return message
    # Strip tags before hard-truncating so we never leave broken HTML tags behind.
    plain = re.sub(r"<[^>]+>", "", message)
    plain = html.unescape(plain)
    escaped = html.escape(plain[: max(0, limit - 16)], quote=True)
    # Never leave half an entity such as "&am" at the cut: Telegram rejects the whole message.
    return re.sub(r"&[A-Za-z0-9#]*$", "", escaped[: max(0, limit - 1)]) + "…"


class TelegramClient:
    """Thin Telegram Bot API client with 429 backoff, redaction, and /start rate limiting."""

    def __init__(
        self,
        token: str,
        *,
        session: requests.Session | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        stop_event: threading.Event | None = None,
        monotonic_fn=time.monotonic,
    ) -> None:
        self._token = (token or "").strip()
        self.session = session or requests.Session()
        self.timeout = timeout
        self.stop_event = stop_event or threading.Event()
        self._monotonic = monotonic_fn
        self._start_last_by_chat: dict[str, float] = {}
        self._start_global_times: deque[float] = deque()

    def _endpoint(self, method: str) -> str:
        return f"{TELEGRAM_API_BASE}/bot{self._token}/{method}"

    def _redact(self, text: str) -> str:
        return redact_secrets(text, (self._token,))

    def _sleep(self, seconds: float) -> bool:
        """Sleep up to ``seconds``, returning True if interrupted by stop_event."""
        if seconds <= 0:
            return self.stop_event.is_set()
        return self.stop_event.wait(timeout=seconds)

    def send_message(
        self,
        chat_id: str,
        text: str,
        *,
        disable_preview: bool = False,
    ) -> SendResult:
        """Send one HTML message, honouring Telegram 429 retry_after."""
        cid = str(chat_id or "").strip()
        if not cid or not self._token:
            return SendResult(chat_id=cid, ok=False, permanent_error=True, error="Missing token or chat ID")

        safe_text = ensure_message_limit(self._redact(text))
        payload = {
            "chat_id": cid,
            "text": safe_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": disable_preview,
        }

        last_err = ""
        for attempt in range(MAX_SEND_ATTEMPTS):
            try:
                response = self.session.post(
                    self._endpoint("sendMessage"),
                    json=payload,
                    timeout=self.timeout,
                    verify=True,
                    allow_redirects=False,
                )
            except requests.exceptions.RequestException as exc:
                last_err = self._redact(str(exc))
                logger.warning("Telegram sendMessage failed for chat %s: %s", cid, last_err)
                return SendResult(chat_id=cid, ok=False, permanent_error=False, error=last_err)

            if response.status_code == 200:
                return SendResult(chat_id=cid, ok=True)

            if response.status_code == 429 and attempt + 1 < MAX_SEND_ATTEMPTS:
                retry_after = 1.0
                try:
                    data = response.json()
                    raw_retry = data.get("parameters", {}).get("retry_after", 1)
                    retry_after = max(0.0, min(float(raw_retry), MAX_RETRY_AFTER_SECONDS))
                except Exception:
                    retry_after = 1.0
                logger.warning(
                    "Telegram rate limit (429) for chat %s; waiting %.1fs before retry.",
                    cid,
                    retry_after,
                )
                if self._sleep(retry_after):
                    return SendResult(chat_id=cid, ok=False, permanent_error=False, error="Interrupted")
                continue

            # 400/403 (blocked bot / chat not found) are permanent for this recipient.
            permanent = response.status_code in (400, 403)
            desc = ""
            try:
                desc = str(response.json().get("description", ""))
            except Exception:
                desc = f"HTTP {response.status_code}"
            last_err = self._redact(desc or f"HTTP {response.status_code}")
            logger.warning(
                "Telegram sendMessage rejected for chat %s (HTTP %d): %s",
                cid,
                response.status_code,
                last_err,
            )
            return SendResult(
                chat_id=cid,
                ok=False,
                permanent_error=permanent,
                error=last_err,
            )

        return SendResult(chat_id=cid, ok=False, permanent_error=False, error=last_err or "Rate limited")

    def broadcast_listing(
        self,
        listing: Listing,
        recipients: Sequence[str],
    ) -> list[SendResult]:
        """Deliver a listing alert to each recipient and return per-recipient results."""
        message = format_listing_message(listing)
        results: list[SendResult] = []
        seen: set[str] = set()
        for chat_id in recipients:
            cid = str(chat_id or "").strip()
            if not cid or cid in seen:
                continue
            seen.add(cid)
            results.append(self.send_message(cid, message, disable_preview=False))
        return results

    def send_admin_notice(self, admin_chat_id: str, title: str, body: str) -> SendResult:
        """Send an HTML-escaped status/error notice to the admin."""
        safe_title = html.escape(self._redact(title), quote=True)
        safe_body = html.escape(self._redact(body), quote=True)
        msg = f"<b>{safe_title}</b>\n\n{safe_body}"
        return self.send_message(admin_chat_id, msg, disable_preview=True)

    def send_test_message(self, chat_id: str, *, location_summary: str = "") -> SendResult:
        """Send one test message verifying Telegram credentials."""
        loc_line = (
            f"\n<b>Locations:</b> {html.escape(location_summary, quote=True)}"
            if location_summary
            else ""
        )
        msg = (
            "<b>Magis Housing Bot — Test Message</b>\n\n"
            "Your Telegram connection is working."
            f"{loc_line}"
        )
        return self.send_message(chat_id, msg, disable_preview=True)

    def _allow_unknown_start_alert(self, chat_id: str) -> bool:
        now = self._monotonic()
        last_for_user = self._start_last_by_chat.get(chat_id)
        if last_for_user is not None and (now - last_for_user) < START_USER_COOLDOWN_SECONDS:
            return False

        while (
            self._start_global_times
            and (now - self._start_global_times[0]) >= START_GLOBAL_WINDOW_SECONDS
        ):
            self._start_global_times.popleft()

        if len(self._start_global_times) >= START_GLOBAL_MAX_ALERTS:
            return False

        self._start_last_by_chat[chat_id] = now
        self._start_global_times.append(now)
        return True

    def poll_start_requests(
        self,
        *,
        offset: int | None,
        admin_chat_id: str,
        known_chat_ids: Iterable[str],
    ) -> int | None:
        """Check for /start messages and notify admin of unknown users (never auto-subscribing)."""
        if not self._token or not admin_chat_id:
            return offset

        params: dict[str, object] = {
            "timeout": 0,
            "allowed_updates": json.dumps(["message"]),
        }
        if offset is not None:
            params["offset"] = offset

        try:
            response = self.session.get(
                self._endpoint("getUpdates"),
                params=params,
                timeout=self.timeout,
                verify=True,
                allow_redirects=False,
            )
            if response.status_code != 200:
                return offset
            data = response.json()
        except Exception as exc:
            logger.debug("Telegram getUpdates failed: %s", self._redact(str(exc)))
            return offset

        if not isinstance(data, dict) or not data.get("ok"):
            return offset

        known = {str(cid).strip() for cid in known_chat_ids if str(cid).strip()}
        known.add(str(admin_chat_id).strip())

        new_offset = offset
        for update in data.get("result", []):
            if not isinstance(update, dict):
                continue
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                new_offset = update_id + 1

            message = update.get("message")
            if not isinstance(message, dict):
                continue
            text = str(message.get("text") or "").strip()
            if not text.startswith("/start"):
                continue

            chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
            sender = message.get("from") if isinstance(message.get("from"), dict) else {}
            chat_id = str(chat.get("id", "")).strip()
            if not chat_id or chat_id in known:
                continue

            if not self._allow_unknown_start_alert(chat_id):
                logger.info("Rate-limited /start notification for chat %s.", chat_id)
                continue

            first = str(sender.get("first_name") or "").strip()
            last = str(sender.get("last_name") or "").strip()
            full_name = f"{first} {last}".strip() or "Unknown"
            username = str(sender.get("username") or "").strip()
            username_text = f"@{username}" if username else "(no username)"

            report = (
                "<b>New /start Request (Not Auto-Subscribed)</b>\n\n"
                f"<b>Chat ID:</b> <code>{html.escape(chat_id, quote=True)}</code>\n"
                f"<b>Name:</b> {html.escape(_truncate_field(full_name, 120), quote=True)}\n"
                f"<b>Username:</b> {html.escape(_truncate_field(username_text, 80), quote=True)}\n\n"
                "To send alerts to this user, add their Chat ID to recipients in your config or GUI."
            )
            logger.info("Received /start from unknown chat %s; notifying admin.", chat_id)
            self.send_message(admin_chat_id, report, disable_preview=True)

        return new_offset

    def detect_chat_id(self, *, timeout_seconds: int = 30) -> tuple[str, str] | None:
        """Wait for a /start message during interactive setup and return (chat_id, display_name)."""
        if not self._token:
            return None
        deadline = self._monotonic() + max(1, timeout_seconds)
        offset: int | None = None

        while self._monotonic() < deadline and not self.stop_event.is_set():
            remaining = max(1, int(min(5, deadline - self._monotonic())))
            params: dict[str, object] = {
                "timeout": remaining,
                "allowed_updates": json.dumps(["message"]),
            }
            if offset is not None:
                params["offset"] = offset
            try:
                response = self.session.get(
                    self._endpoint("getUpdates"),
                    params=params,
                    timeout=remaining + 10,
                    verify=True,
                    allow_redirects=False,
                )
                if response.status_code == 401:
                    raise TelegramError("Telegram rejected the bot token (401 Unauthorized).")
                if response.status_code == 409:
                    raise TelegramError(
                        "Another program is already reading this bot's messages. Stop it and try again."
                    )
                if response.status_code != 200:
                    self._sleep(2.0)
                    continue
                data = response.json()
            except TelegramError:
                raise
            except requests.exceptions.RequestException as exc:
                raise TelegramError(f"Could not reach Telegram API: {self._redact(str(exc))}") from exc
            except Exception:
                self._sleep(2.0)
                continue

            if not isinstance(data, dict) or not data.get("ok"):
                self._sleep(2.0)
                continue

            for update in data.get("result", []):
                if not isinstance(update, dict):
                    continue
                uid = update.get("update_id")
                if isinstance(uid, int):
                    offset = uid + 1
                msg = update.get("message")
                if not isinstance(msg, dict):
                    continue
                text = str(msg.get("text") or "").strip()
                if not text.startswith("/start"):
                    continue
                chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
                sender = msg.get("from") if isinstance(msg.get("from"), dict) else {}
                if chat.get("type", "private") != "private":
                    continue
                cid = str(chat.get("id", "")).strip()
                if cid:
                    name = f"{sender.get('first_name', '')} {sender.get('last_name', '')}".strip()
                    return cid, name or "Unknown"

        return None
