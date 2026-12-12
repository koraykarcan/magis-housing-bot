"""Tests for magisbot.cli."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

from magisbot import __version__
from magisbot.cli import main
from magisbot.config import Config, save_config
from magisbot.source import Listing
from magisbot.telegram import SendResult


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["--version"])
    assert rc == 0
    out = capsys.readouterr().out
    assert __version__ in out


def test_locations_command_json(capsys: pytest.CaptureFixture[str]) -> None:
    with mock.patch("magisbot.cli.MagisClient.discover_locations", return_value=["Eindhoven", "Tilburg"]):
        rc = main(["locations", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["locations"] == ["Eindhoven", "Tilburg"]


def test_check_requires_no_telegram_config_and_warns_on_unlisted_city(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "config.json"  # does not even exist yet!
    sample = Listing(
        url="https://magisrealestate.com/for-rent/the-city/unit-1",
        title="The City • Studio 1",
        city="Tilburg",
        price_text="€ 750,00",
        price_min_eur=750.0,
        price_max_eur=750.0,
        size_text="24 m²",
        size_min_m2=24.0,
        size_max_m2=24.0,
    )

    with (
        mock.patch("magisbot.cli.MagisClient.discover_locations", return_value=["Eindhoven", "Tilburg"]),
        mock.patch("magisbot.cli.MagisClient.fetch_listings", return_value=[sample]),
    ):
        rc = main(["--config", str(cfg_path), "check", "--city", "Breda"])

    assert rc == 0
    captured = capsys.readouterr()
    assert "Warning:" in captured.err
    assert "Breda" in captured.err
    assert "The City • Studio 1" in captured.out
    # Must NOT write config or state files during `check`.
    assert not cfg_path.exists()
    assert not (tmp_path / "state.json").exists()


def test_check_without_location_fails_with_clear_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = main(["--config", str(tmp_path / "missing.json"), "check"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "No locations specified" in err


def test_test_telegram_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / "config.json"
    save_config(
        Config(
            telegram_token="123456789:replace-me-token-value",
            admin_chat_id="987654321",
            locations=["Tilburg"],
        ),
        cfg_path,
        env={},
    )
    with mock.patch("magisbot.cli.TelegramClient.send_test_message", return_value=SendResult("987654321", True)):
        rc = main(["--config", str(cfg_path), "test-telegram"])
    assert rc == 0
    assert "987654321" in capsys.readouterr().out
