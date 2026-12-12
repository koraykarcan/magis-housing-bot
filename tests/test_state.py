"""Tests for magisbot.state."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from magisbot.state import BotState, StateStore


def test_state_round_trip_and_0600_permissions(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    store = StateStore(path)

    state = BotState(update_offset=42)
    scope = state.scope("locations:tilburg")
    scope.initialized = True
    scope.record_delivery("https://magisrealestate.com/for-rent/a/1", ["111"])
    scope.mark_seen("https://magisrealestate.com/for-rent/a/2")
    store.save(state)

    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    loaded = store.load()
    assert loaded.update_offset == 42
    loaded_scope = loaded.scope("locations:tilburg")
    assert loaded_scope.initialized is True
    assert loaded_scope.is_seen("https://magisrealestate.com/for-rent/a/2")
    assert loaded_scope.delivered_to("https://magisrealestate.com/for-rent/a/1") == {"111"}
    # Switching to a different location scope starts uninitialized.
    assert loaded.scope("locations:eindhoven").initialized is False


def test_mark_seen_clears_partial_delivery(tmp_path: Path) -> None:
    state = BotState()
    scope = state.scope("all")
    url = "https://magisrealestate.com/for-rent/a/1"
    scope.record_delivery(url, ["111"])
    assert scope.delivered_to(url) == {"111"}
    scope.mark_seen(url)
    assert scope.is_seen(url)
    assert scope.delivered_to(url) == set()
