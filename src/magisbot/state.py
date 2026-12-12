"""Atomic JSON persistence for seen listings, delivery tracking, and Telegram offset."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from magisbot.config import atomic_write_json

logger = logging.getLogger("magisbot.state")

STATE_VERSION = 1
MAX_SEEN_PER_SCOPE = 1000
MAX_DELIVERED_TRACKED = 500
# A listing missing from this many complete fetches in a row is forgotten, so it alerts again
# when the same page becomes available later. More than one, to ride out short site glitches.
FORGET_AFTER_MISSING = 3


@dataclass
class ScopeState:
    """Saved seen/delivery state for one location filter scope."""

    initialized: bool = False
    seen: list[str] = field(default_factory=list)
    delivered: dict[str, list[str]] = field(default_factory=dict)
    missing: dict[str, int] = field(default_factory=dict)

    def is_seen(self, listing_id: str) -> bool:
        return listing_id in self.seen

    def delivered_to(self, listing_id: str) -> set[str]:
        return set(self.delivered.get(listing_id, []))

    def record_delivery(self, listing_id: str, chat_ids: list[str]) -> None:
        if not chat_ids:
            return
        existing = list(self.delivered.get(listing_id, []))
        seen_ids = set(existing)
        for cid in chat_ids:
            if cid not in seen_ids:
                existing.append(cid)
                seen_ids.add(cid)
        self.delivered[listing_id] = existing
        # Keep delivered map bounded.
        while len(self.delivered) > MAX_DELIVERED_TRACKED:
            oldest_key = next(iter(self.delivered))
            self.delivered.pop(oldest_key, None)

    def mark_seen(self, listing_id: str) -> None:
        if listing_id not in self.seen:
            self.seen.append(listing_id)
            if len(self.seen) > MAX_SEEN_PER_SCOPE:
                self.seen = self.seen[-MAX_SEEN_PER_SCOPE:]
        self.delivered.pop(listing_id, None)

    def update_presence(self, available_ids: set[str]) -> bool:
        """Forget listings that stayed unavailable. Returns True if anything changed."""
        before = dict(self.missing)
        tracked = [*self.seen, *(key for key in self.delivered if key not in self.seen)]
        self.missing = {
            item: before.get(item, 0) + 1 for item in tracked if item not in available_ids
        }
        for item in [k for k, count in self.missing.items() if count >= FORGET_AFTER_MISSING]:
            del self.missing[item]
            self.delivered.pop(item, None)
            if item in self.seen:
                self.seen.remove(item)
        return self.missing != before

    def to_dict(self) -> dict[str, Any]:
        return {
            "initialized": self.initialized,
            "seen": self.seen[-MAX_SEEN_PER_SCOPE:],
            "delivered": self.delivered,
            "missing": self.missing,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ScopeState:
        if not isinstance(raw, dict):
            return cls()
        seen_raw = raw.get("seen", [])
        seen: list[str] = []
        if isinstance(seen_raw, list):
            seen_set: set[str] = set()
            for item in seen_raw:
                s = str(item)
                if s and s not in seen_set:
                    seen_set.add(s)
                    seen.append(s)
            seen = seen[-MAX_SEEN_PER_SCOPE:]

        delivered_raw = raw.get("delivered", {})
        delivered: dict[str, list[str]] = {}
        if isinstance(delivered_raw, dict):
            for k, v in delivered_raw.items():
                if isinstance(v, list):
                    delivered[str(k)] = [str(cid) for cid in v if str(cid)]

        missing_raw = raw.get("missing", {})
        missing: dict[str, int] = {}
        if isinstance(missing_raw, dict):
            missing = {
                str(k): v
                for k, v in missing_raw.items()
                if isinstance(v, int) and not isinstance(v, bool)
            }

        return cls(
            initialized=bool(raw.get("initialized", False)),
            seen=seen,
            delivered=delivered,
            missing=missing,
        )


@dataclass
class BotState:
    """Persistent state stored alongside config.json."""

    version: int = STATE_VERSION
    update_offset: int | None = None
    scopes: dict[str, ScopeState] = field(default_factory=dict)

    def scope(self, scope_key: str) -> ScopeState:
        if scope_key not in self.scopes:
            self.scopes[scope_key] = ScopeState()
        return self.scopes[scope_key]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "update_offset": self.update_offset,
            "scopes": {k: v.to_dict() for k, v in self.scopes.items()},
        }

    @classmethod
    def from_dict(cls, raw: Any) -> BotState:
        if not isinstance(raw, dict):
            return cls()
        offset_raw = raw.get("update_offset")
        offset: int | None = None
        if isinstance(offset_raw, int) and not isinstance(offset_raw, bool):
            offset = offset_raw
        scopes_raw = raw.get("scopes", {})
        scopes: dict[str, ScopeState] = {}
        if isinstance(scopes_raw, dict):
            for key, value in scopes_raw.items():
                scopes[str(key)] = ScopeState.from_dict(value)
        return cls(version=STATE_VERSION, update_offset=offset, scopes=scopes)


class StateStore:
    """Loads and atomically saves BotState."""

    def __init__(self, path: Path) -> None:
        self.path = path.expanduser()

    def load(self) -> BotState:
        if not self.path.exists():
            return BotState()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Could not read state file %s (%s); starting fresh.", self.path, exc)
            return BotState()
        return BotState.from_dict(raw)

    def save(self, state: BotState) -> None:
        atomic_write_json(self.path, state.to_dict())
