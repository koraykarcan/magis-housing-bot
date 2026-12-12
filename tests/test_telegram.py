"""Tests for magisbot.telegram (redaction, escaping, 429 retry, /start rate limit)."""

from __future__ import annotations

import logging
import threading
from unittest import mock

from magisbot.source import Listing
from magisbot.telegram import (
    MAX_MESSAGE_LENGTH,
    START_GLOBAL_MAX_ALERTS,
    TelegramClient,
    TokenRedactingFilter,
    format_listing_message,
)


class FakeResp:
    def __init__(self, status_code: int = 200, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {"ok": status_code == 200}

    def json(self) -> dict:
        return self._payload


def test_token_redacting_filter_scrubs_messages_args_and_exceptions() -> None:
    secret_token = "123456789:ABCdefGHIjklMNOpqrSTUvwxYZ12345"
    flt = TokenRedactingFilter([secret_token])

    records: list[str] = []

    class CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(self.format(record))

    test_logger = logging.getLogger("test.redaction")
    test_logger.setLevel(logging.DEBUG)
    test_logger.propagate = False
    handler = CaptureHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(flt)
    test_logger.addHandler(handler)

    try:
        test_logger.error("POST https://api.telegram.org/bot%s/sendMessage failed", secret_token)
        try:
            raise RuntimeError(f"boom at https://api.telegram.org/bot{secret_token}/getUpdates")
        except RuntimeError:
            test_logger.exception("Unhandled error")
    finally:
        test_logger.removeHandler(handler)

    assert len(records) == 2
    for line in records:
        assert secret_token not in line
        assert "<REDACTED>" in line


def test_format_listing_message_escapes_html_enforces_limit_and_checks_url() -> None:
    listing = Listing(
        url="https://magisrealestate.com/for-rent/the-city/unit-1",
        title='<script>alert("xss")</script> & Studio ' + ("A" * 5000),
        address="Tilburg & <b>Center</b>",
        price_text="€ 750 < 800",
        size_text="22 m²",
    )
    msg = format_listing_message(listing)
    assert len(msg) <= MAX_MESSAGE_LENGTH
    assert "<script>" not in msg
    assert "&lt;script&gt;" in msg
    assert "https://magisrealestate.com/for-rent/the-city/unit-1" in msg

    # Unsafe third-party URL must NOT be placed into the message.
    unsafe = Listing(
        url="https://evil.example/phish",
        title="Suspicious",
        price_text="€ 500",
    )
    unsafe_msg = format_listing_message(unsafe)
    assert "evil.example" not in unsafe_msg


def test_send_message_honors_429_retry_after() -> None:
    session = mock.MagicMock()
    session.post.side_effect = [
        FakeResp(429, {"ok": False, "parameters": {"retry_after": 3}}),
        FakeResp(200, {"ok": True}),
    ]
    stop = threading.Event()
    tg = TelegramClient("123456789:replace-me-token-value", session=session, stop_event=stop)

    waited: list[float] = []
    with mock.patch.object(stop, "wait", side_effect=lambda timeout=None: (waited.append(timeout), False)[1]):
        result = tg.send_message("999", "Hello")

    assert result.ok is True
    assert waited == [3.0]
    assert session.post.call_count == 2


def test_poll_start_requests_notifies_admin_never_subscribes_and_rate_limits() -> None:
    now = [1000.0]
    session = mock.MagicMock()
    tg = TelegramClient(
        "123456789:replace-me-token-value",
        session=session,
        monotonic_fn=lambda: now[0],
    )

    updates = {
        "ok": True,
        "result": [
            {
                "update_id": 100,
                "message": {
                    "text": "/start",
                    "chat": {"id": 777},
                    "from": {"first_name": "<b>Bob</b>", "username": "bob_s"},
                },
            },
            # Duplicate /start from same user immediately -> must be rate-limited
            {
                "update_id": 101,
                "message": {
                    "text": "/start",
                    "chat": {"id": 777},
                    "from": {"first_name": "Bob"},
                },
            },
            # Known user -> ignored
            {
                "update_id": 102,
                "message": {
                    "text": "/start",
                    "chat": {"id": 111},
                    "from": {"first_name": "Known"},
                },
            },
        ],
    }
    session.get.return_value = FakeResp(200, updates)
    session.post.return_value = FakeResp(200, {"ok": True})

    next_offset = tg.poll_start_requests(
        offset=None,
        admin_chat_id="999",
        known_chat_ids=["111", "999"],
    )
    assert next_offset == 103
    # Only ONE admin notification sent (777 once; duplicate rate-limited; 111 known).
    assert session.post.call_count == 1
    sent_payload = session.post.call_args.kwargs["json"]
    assert sent_payload["chat_id"] == "999"
    assert "777" in sent_payload["text"]
    assert "&lt;b&gt;Bob&lt;/b&gt;" in sent_payload["text"]

    # Global burst rate limit caps alerts across many distinct unknown chat IDs.
    burst = {
        "ok": True,
        "result": [
            {
                "update_id": 200 + i,
                "message": {
                    "text": "/start",
                    "chat": {"id": 5000 + i},
                    "from": {"first_name": f"User{i}"},
                },
            }
            for i in range(START_GLOBAL_MAX_ALERTS + 4)
        ],
    }
    session.get.return_value = FakeResp(200, burst)
    session.post.reset_mock()
    tg.poll_start_requests(offset=103, admin_chat_id="999", known_chat_ids=["999"])
    # 1 alert was already used in the current 5-minute window, so only (MAX - 1) more allowed.
    assert session.post.call_count == START_GLOBAL_MAX_ALERTS - 1
