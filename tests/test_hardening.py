"""Regression tests for the pre-release security review."""

from __future__ import annotations

import json
import re
import time
from unittest import mock

import pytest

from magisbot import source
from magisbot.config import load_config, save_config
from magisbot.source import MagisClient, MagisNetworkError, is_safe_magis_url
from magisbot.telegram import TelegramClient, TelegramError, ensure_message_limit, redact_secrets

TOKEN = "123456789:AAFakeFakeFakeFakeFakeFakeFakeFake1-"


@pytest.mark.parametrize("text", [TOKEN, TOKEN.replace(":", "%3A"), TOKEN.replace(":", "%3a"), TOKEN[10:]])
def test_every_form_of_the_token_is_redacted(text: str) -> None:
    assert TOKEN[10:] not in redact_secrets(f"error at {text} end", [TOKEN])


def test_unregistered_token_ending_in_hyphen_is_fully_redacted() -> None:
    assert redact_secrets(TOKEN).strip("<>") == "REDACTED" or "1-" not in redact_secrets(TOKEN)


def test_truncation_never_cuts_an_entity() -> None:
    for limit in range(20, 40):
        cut = ensure_message_limit("&amp;" * 50, limit)
        assert len(cut) <= limit
        assert not re.search(r"&(?![a-z]+;)", cut.replace("&amp;", ""))


@pytest.mark.parametrize(
    "url",
    [
        "https://user@magisrealestate.com/",
        "https://@magisrealestate.com/",
        "https://magisrealestate.com:8443/",
        "https://evil.example\\\\@magisrealestate.com/",
        "https://magisrealestate.com.evil.example/",
    ],
)
def test_unsafe_urls_are_rejected(url: str) -> None:
    assert not is_safe_magis_url(url)


def test_redirect_to_another_host_is_refused() -> None:
    session = mock.MagicMock()
    session.get.return_value = mock.Mock(status_code=302, headers={"Location": "https://evil.example/"})
    with pytest.raises(MagisNetworkError):
        MagisClient(session=session)._get(source.FOR_RENT_URL)
    assert session.get.call_count == 1


def test_broken_link_does_not_crash_the_parser() -> None:
    assert source._normalize_listing_url("https://[broken") is None


def test_size_pattern_stays_fast_on_long_digit_runs() -> None:
    started = time.monotonic()
    source._SIZE_RANGE_RE.search("1" * 50_000)
    assert time.monotonic() - started < 1


def test_detect_fails_fast_when_another_reader_is_active() -> None:
    session = mock.MagicMock()
    session.get.return_value = mock.Mock(status_code=409)
    client = TelegramClient(TOKEN, session=session)
    with pytest.raises(TelegramError):
        client.detect_chat_id(timeout_seconds=5)


def test_environment_token_is_not_written_to_disk(tmp_path, monkeypatch) -> None:
    path = tmp_path / "config.json"
    monkeypatch.setenv("MAGISBOT_TELEGRAM_TOKEN", TOKEN)
    save_config(load_config(path), path)
    assert TOKEN not in json.dumps(json.loads(path.read_text()))
