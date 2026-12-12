"""Tests for magisbot.config."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from magisbot.config import (
    ENV_ADMIN_CHAT_ID,
    ENV_TELEGRAM_TOKEN,
    MIN_CHECK_INTERVAL,
    Config,
    ConfigError,
    Recipient,
    load_config,
    save_config,
)


def test_defaults_have_no_hardcoded_city_secrets_or_blacklist() -> None:
    cfg = Config()
    assert cfg.telegram_token == ""
    assert cfg.admin_chat_id == ""
    assert cfg.locations == []
    assert cfg.all_locations is False
    assert cfg.excluded_keywords == []
    assert cfg.max_price is None
    assert cfg.min_size is None


def test_validation_rules() -> None:
    cfg = Config()
    with pytest.raises(ConfigError, match="No locations configured"):
        cfg.validate(require_telegram=False, require_locations=True)

    cfg.all_locations = True
    # Valid for `check` (no Telegram required)
    cfg.validate(require_telegram=False, require_locations=True)

    with pytest.raises(ConfigError, match="Telegram bot token is missing"):
        cfg.validate(require_telegram=True, require_locations=True)

    cfg.telegram_token = "123456789:replace-me"
    with pytest.raises(ConfigError, match="Admin chat ID is missing"):
        cfg.validate(require_telegram=True, require_locations=True)

    cfg.admin_chat_id = "987654321"
    cfg.validate(require_telegram=True, require_locations=True)

    cfg.check_interval = MIN_CHECK_INTERVAL - 1
    with pytest.raises(ConfigError, match="at least 30 seconds"):
        cfg.validate(require_telegram=True, require_locations=True)


def test_env_overrides_are_never_written_to_disk(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    save_config(
        Config(
            telegram_token="",
            admin_chat_id="",
            locations=["Tilburg"],
            check_interval=60,
        ),
        cfg_path,
        env={},
    )

    env = {
        ENV_TELEGRAM_TOKEN: "111111111:env-secret-token-value",
        ENV_ADMIN_CHAT_ID: "555555",
    }
    loaded = load_config(cfg_path, env=env)
    assert loaded.telegram_token == "111111111:env-secret-token-value"
    assert loaded.admin_chat_id == "555555"
    assert loaded.token_from_env is True
    assert loaded.admin_from_env is True

    # Modify a non-secret setting and save back to disk.
    loaded.locations.append("Eindhoven")
    save_config(loaded, cfg_path, env=env)

    on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert on_disk["telegram_token"] == ""
    assert on_disk["admin_chat_id"] == ""
    assert on_disk["locations"] == ["Tilburg", "Eindhoven"]


def test_atomic_save_sets_0600_on_posix(tmp_path: Path) -> None:
    cfg_path = tmp_path / "subdir" / "config.json"
    cfg = Config(
        telegram_token="123456789:replace-me",
        admin_chat_id="987654321",
        recipients=[Recipient(id="111", name="Alice")],
        locations=["Eindhoven"],
        check_interval=45,
        max_price=1200.0,
        min_size=20.0,
    )
    save_config(cfg, cfg_path, env={})

    if os.name == "posix":
        mode = stat.S_IMODE(cfg_path.stat().st_mode)
        assert mode == 0o600

    reloaded = load_config(cfg_path, env={})
    assert reloaded.telegram_token == "123456789:replace-me"
    assert reloaded.admin_chat_id == "987654321"
    assert reloaded.all_recipient_ids() == ["111", "987654321"]
    assert reloaded.max_price == 1200.0
    assert reloaded.min_size == 20.0


def test_location_scope_key_normalization() -> None:
    c1 = Config(locations=["Tilburg", "Eindhoven"])
    c2 = Config(locations=["eindhoven", " Tilburg "])
    c3 = Config(locations=["Tilburg"])
    c4 = Config(all_locations=True)

    assert c1.location_scope_key() == c2.location_scope_key()
    assert c1.location_scope_key() != c3.location_scope_key()
    assert c4.location_scope_key() == "all"
