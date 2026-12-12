"""Configuration loading, validation, and atomic persistence for magisbot."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from platformdirs import user_config_dir

APP_NAME = "magisbot"
ENV_TELEGRAM_TOKEN = "MAGISBOT_TELEGRAM_TOKEN"
ENV_ADMIN_CHAT_ID = "MAGISBOT_ADMIN_CHAT_ID"

DEFAULT_CHECK_INTERVAL = 60
MIN_CHECK_INTERVAL = 30


class ConfigError(ValueError):
    """Raised when configuration is missing or invalid."""


def default_config_dir() -> Path:
    """Return the per-user OS configuration directory for magisbot."""
    return Path(user_config_dir(APP_NAME, appauthor=False))


def default_config_path() -> Path:
    """Return the default path to config.json."""
    return default_config_dir() / "config.json"


def state_path_for_config(config_path: Path) -> Path:
    """Return the state.json path paired with a given config file."""
    return config_path.expanduser().resolve().parent / "state.json"


def atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write JSON to ``path`` with 0600 permissions on POSIX."""
    target = path.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(target.parent, 0o700)

    data = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    tmp_path = target.parent / f".{target.name}.{secrets.token_hex(6)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(tmp_path, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            raise
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        if os.name == "posix":
            os.chmod(target, 0o600)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


@dataclass
class Recipient:
    """A Telegram alert recipient."""

    id: str
    name: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "name": self.name}


@dataclass
class Config:
    """Runtime configuration for Magis Housing Bot."""

    telegram_token: str = ""
    admin_chat_id: str = ""
    recipients: list[Recipient] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    all_locations: bool = False
    check_interval: int = DEFAULT_CHECK_INTERVAL
    max_price: float | None = None
    min_size: float | None = None
    excluded_keywords: list[str] = field(default_factory=list)

    # Track environment overrides so env secrets are never written back to disk.
    _token_from_env: bool = field(default=False, repr=False, compare=False)
    _admin_from_env: bool = field(default=False, repr=False, compare=False)
    _disk_telegram_token: str = field(default="", repr=False, compare=False)
    _disk_admin_chat_id: str = field(default="", repr=False, compare=False)

    @property
    def token_from_env(self) -> bool:
        return self._token_from_env

    @property
    def admin_from_env(self) -> bool:
        return self._admin_from_env

    def all_recipient_ids(self) -> list[str]:
        """Return deduplicated recipient chat IDs including the admin chat ID."""
        ordered: list[str] = []
        seen: set[str] = set()
        for r in self.recipients:
            cid = r.id.strip()
            if cid and cid not in seen:
                seen.add(cid)
                ordered.append(cid)
        admin = self.admin_chat_id.strip()
        if admin and admin not in seen:
            seen.add(admin)
            ordered.append(admin)
        return ordered

    def location_scope_key(self) -> str:
        """Stable key identifying the configured location filter."""
        if self.all_locations:
            return "all"
        cleaned = sorted({loc.strip().lower() for loc in self.locations if loc.strip()})
        return "locations:" + "|".join(cleaned)

    def location_summary(self) -> str:
        """Human-readable summary of watched locations."""
        if self.all_locations:
            return "all cities on Magis"
        cleaned = [loc.strip() for loc in self.locations if loc.strip()]
        return ", ".join(cleaned) if cleaned else "(none)"

    def validate(
        self,
        *,
        require_telegram: bool = True,
        require_locations: bool = True,
    ) -> None:
        """Validate configuration and raise ConfigError with a clear message."""
        if not isinstance(self.check_interval, int) or isinstance(self.check_interval, bool):
            raise ConfigError("check_interval must be an integer number of seconds.")
        if self.check_interval < MIN_CHECK_INTERVAL:
            raise ConfigError(
                f"check_interval must be at least {MIN_CHECK_INTERVAL} seconds "
                f"(got {self.check_interval})."
            )
        if self.max_price is not None and self.max_price <= 0:
            raise ConfigError("max_price must be greater than 0.")
        if self.min_size is not None and self.min_size < 0:
            raise ConfigError("min_size must be 0 or greater.")

        cleaned_locations = [loc.strip() for loc in self.locations if loc.strip()]
        if require_locations and not self.all_locations and not cleaned_locations:
            raise ConfigError(
                "No locations configured. Run 'magisbot init', select at least one city, "
                "or enable all_locations / --everywhere."
            )

        if require_telegram:
            if not self.telegram_token.strip():
                raise ConfigError(
                    f"Telegram bot token is missing. Run 'magisbot init' or set {ENV_TELEGRAM_TOKEN}."
                )
            if not self.admin_chat_id.strip():
                raise ConfigError(
                    f"Admin chat ID is missing. Run 'magisbot init' or set {ENV_ADMIN_CHAT_ID}."
                )


def _parse_optional_float(value: Any, field_name: str) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ConfigError(f"{field_name} must be a number.")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{field_name} must be a valid number.") from exc


def _parse_int(value: Any, field_name: str, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ConfigError(f"{field_name} must be an integer.")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{field_name} must be an integer.") from exc


def _parse_recipients(raw: Any) -> list[Recipient]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError("recipients must be a list.")
    result: list[Recipient] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, dict):
            cid = str(item.get("id", "")).strip()
            name = str(item.get("name", "")).strip()
        elif isinstance(item, (str, int)) and not isinstance(item, bool):
            cid = str(item).strip()
            name = ""
        else:
            raise ConfigError("Each recipient must be a chat ID string or {id, name} object.")
        if cid and cid not in seen:
            seen.add(cid)
            result.append(Recipient(id=cid, name=name))
    return result


def _parse_str_list(raw: Any, field_name: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(f"{field_name} must be a list of strings.")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item).strip()
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
    return out


def load_config(path: Path | None = None, *, env: dict[str, str] | None = None) -> Config:
    """Load config from JSON (if present) and apply environment variable overrides."""
    config_path = (path or default_config_path()).expanduser()
    env_map = os.environ if env is None else env

    raw: dict[str, Any] = {}
    if config_path.exists():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Invalid JSON in config file {config_path}: {exc.msg}") from exc
        except OSError as exc:
            raise ConfigError(f"Could not read config file {config_path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError(f"Config file {config_path} must contain a JSON object.")
        raw = loaded

    disk_token = str(raw.get("telegram_token", "") or "").strip()
    disk_admin = str(raw.get("admin_chat_id", "") or "").strip()

    env_token = str(env_map.get(ENV_TELEGRAM_TOKEN, "") or "").strip()
    env_admin = str(env_map.get(ENV_ADMIN_CHAT_ID, "") or "").strip()

    token_from_env = bool(env_token)
    admin_from_env = bool(env_admin)

    return Config(
        telegram_token=env_token if token_from_env else disk_token,
        admin_chat_id=env_admin if admin_from_env else disk_admin,
        recipients=_parse_recipients(raw.get("recipients")),
        locations=_parse_str_list(raw.get("locations"), "locations"),
        all_locations=bool(raw.get("all_locations", False)),
        check_interval=_parse_int(raw.get("check_interval"), "check_interval", DEFAULT_CHECK_INTERVAL),
        max_price=_parse_optional_float(raw.get("max_price"), "max_price"),
        min_size=_parse_optional_float(raw.get("min_size"), "min_size"),
        excluded_keywords=_parse_str_list(raw.get("excluded_keywords"), "excluded_keywords"),
        _token_from_env=token_from_env,
        _admin_from_env=admin_from_env,
        _disk_telegram_token=disk_token,
        _disk_admin_chat_id=disk_admin,
    )


def save_config(
    config: Config,
    path: Path | None = None,
    *,
    env: dict[str, str] | None = None,
) -> Path:
    """Save config atomically with 0600 permissions, never persisting env overrides."""
    config_path = (path or default_config_path()).expanduser()
    env_map = os.environ if env is None else env

    env_token = str(env_map.get(ENV_TELEGRAM_TOKEN, "") or "").strip()
    env_admin = str(env_map.get(ENV_ADMIN_CHAT_ID, "") or "").strip()

    if config._token_from_env and env_token and config.telegram_token.strip() == env_token:
        token_to_write = config._disk_telegram_token
    else:
        token_to_write = config.telegram_token.strip()

    if config._admin_from_env and env_admin and config.admin_chat_id.strip() == env_admin:
        admin_to_write = config._disk_admin_chat_id
    else:
        admin_to_write = config.admin_chat_id.strip()

    payload = {
        "telegram_token": token_to_write,
        "admin_chat_id": admin_to_write,
        "recipients": [r.to_dict() for r in config.recipients if r.id.strip()],
        "locations": [loc.strip() for loc in config.locations if loc.strip()],
        "all_locations": bool(config.all_locations),
        "check_interval": int(config.check_interval),
        "max_price": config.max_price,
        "min_size": config.min_size,
        "excluded_keywords": [kw.strip() for kw in config.excluded_keywords if kw.strip()],
    }

    atomic_write_json(config_path, payload)
    config._disk_telegram_token = token_to_write
    config._disk_admin_chat_id = admin_to_write
    return config_path
