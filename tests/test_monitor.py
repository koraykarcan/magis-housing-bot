"""Tests for magisbot.monitor (baseline, restart, delivery guarantees, recovery)."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

from magisbot.config import Config, Recipient
from magisbot.monitor import MagisMonitor
from magisbot.source import Listing, MagisNetworkError, MagisParseError
from magisbot.state import StateStore
from magisbot.telegram import SendResult


def _listing(slug: str, price: float = 800.0) -> Listing:
    return Listing(
        url=f"https://magisrealestate.com/for-rent/building/{slug}",
        title=f"Unit {slug}",
        city="Tilburg",
        price_text=f"€ {price:.2f}",
        price_min_eur=price,
        price_max_eur=price,
        size_text="25 m²",
        size_min_m2=25.0,
        size_max_m2=25.0,
    )


def _config(locations: list[str] | None = None, recipients: list[Recipient] | None = None) -> Config:
    return Config(
        telegram_token="123456789:replace-me-token-value",
        admin_chat_id="999",
        recipients=recipients if recipients is not None else [Recipient(id="111", name="Alice")],
        locations=locations if locations is not None else ["Tilburg"],
        check_interval=60,
    )


def test_first_run_baselines_without_flood_and_restart_reports_new_listing(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    source = mock.MagicMock()
    tg = mock.MagicMock()
    tg.poll_start_requests.return_value = None

    # First run: two listings exist -> recorded as baseline, NO broadcast_listing flood.
    source.fetch_listings.return_value = [_listing("1"), _listing("2")]
    mon1 = MagisMonitor(_config(), state_store=store, source_client=source, telegram_client=tg)
    r1 = mon1.run_once()
    assert r1.ok is True
    assert r1.baselined is True
    assert tg.broadcast_listing.call_count == 0
    assert tg.send_admin_notice.call_count == 1  # single start summary

    # Simulate restart with a brand new Monitor instance reading saved state.
    # Listing 3 appeared while the bot was off -> MUST be reported!
    source.fetch_listings.return_value = [_listing("1"), _listing("2"), _listing("3")]
    tg.broadcast_listing.return_value = [SendResult("111", True), SendResult("999", True)]
    mon2 = MagisMonitor(_config(), state_store=store, source_client=source, telegram_client=tg)
    r2 = mon2.run_once()
    assert r2.ok is True
    assert r2.baselined is False
    assert r2.notified_count == 1
    assert tg.broadcast_listing.call_count == 1
    assert tg.broadcast_listing.call_args.args[0].title == "Unit 3"


def test_changing_locations_rebaselines_without_flood(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    source = mock.MagicMock()
    tg = mock.MagicMock()
    tg.poll_start_requests.return_value = None

    source.fetch_listings.return_value = [_listing("1")]
    mon_tilburg = MagisMonitor(_config(["Tilburg"]), state_store=store, source_client=source, telegram_client=tg)
    mon_tilburg.run_once()

    # User switches to Eindhoven -> new scope re-baselines without flooding existing Eindhoven homes.
    source.fetch_listings.return_value = [_listing("eindhoven-1"), _listing("eindhoven-2")]
    mon_ehv = MagisMonitor(_config(["Eindhoven"]), state_store=store, source_client=source, telegram_client=tg)
    rep = mon_ehv.run_once()
    assert rep.baselined is True
    assert tg.broadcast_listing.call_count == 0


def test_telegram_outage_never_marks_seen_and_partial_delivery_never_duplicates(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    source = mock.MagicMock()
    tg = mock.MagicMock()
    tg.poll_start_requests.return_value = None

    # Baseline with empty results
    source.fetch_listings.return_value = []
    mon = MagisMonitor(_config(), state_store=store, source_client=source, telegram_client=tg)
    mon.run_once()

    # New listing arrives, but Telegram is completely down (both recipients fail transiently).
    new_item = _listing("fresh")
    source.fetch_listings.return_value = [new_item]
    tg.broadcast_listing.return_value = [
        SendResult("111", False, permanent_error=False, error="timeout"),
        SendResult("999", False, permanent_error=False, error="timeout"),
    ]
    r_outage = mon.run_once()
    assert r_outage.notified_count == 0
    assert not store.load().scope("locations:tilburg").is_seen(new_item.url)

    # Next cycle: 111 succeeds, 999 still fails transiently.
    tg.broadcast_listing.reset_mock()
    tg.broadcast_listing.return_value = [
        SendResult("111", True),
        SendResult("999", False, permanent_error=False, error="502"),
    ]
    r_partial = mon.run_once()
    assert r_partial.notified_count == 1
    assert tg.broadcast_listing.call_args.args[1] == ["111", "999"]

    # Third cycle: ONLY 999 is retried (111 MUST NOT receive a duplicate!).
    tg.broadcast_listing.reset_mock()
    tg.broadcast_listing.return_value = [SendResult("999", True)]
    r_finish = mon.run_once()
    assert r_finish.notified_count == 1
    assert tg.broadcast_listing.call_args.args[1] == ["999"]
    assert store.load().scope("locations:tilburg").is_seen(new_item.url)

    # Fourth cycle: already seen -> no further sends.
    tg.broadcast_listing.reset_mock()
    mon.run_once()
    assert tg.broadcast_listing.call_count == 0


def test_fetch_failure_alerts_once_and_recovery_alerts_once(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    source = mock.MagicMock()
    tg = mock.MagicMock()
    tg.poll_start_requests.return_value = None

    mon = MagisMonitor(_config(), state_store=store, source_client=source, telegram_client=tg)

    # First baseline succeeds
    source.fetch_listings.return_value = [_listing("1")]
    mon.run_once()
    tg.send_admin_notice.reset_mock()

    # Two consecutive failures -> only ONE failure alert sent to admin.
    source.fetch_listings.side_effect = [
        MagisNetworkError("connection reset"),
        MagisParseError("broken HTML"),
    ]
    assert mon.run_once().ok is False
    assert mon.run_once().ok is False
    assert tg.send_admin_notice.call_count == 1
    assert "Error" in tg.send_admin_notice.call_args.args[1]

    # Recovery -> ONE recovery alert sent; subsequent OK polls send nothing.
    tg.send_admin_notice.reset_mock()
    source.fetch_listings.side_effect = None
    source.fetch_listings.return_value = [_listing("1")]
    assert mon.run_once().ok is True
    assert tg.send_admin_notice.call_count == 1
    assert "Recovered" in tg.send_admin_notice.call_args.args[1]

    tg.send_admin_notice.reset_mock()
    assert mon.run_once().ok is True
    assert tg.send_admin_notice.call_count == 0


def test_interval_enforces_minimum_with_jitter(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    cfg = _config()
    cfg.check_interval = 5  # below minimum 30s
    mon = MagisMonitor(
        cfg,
        state_store=store,
        source_client=mock.MagicMock(),
        telegram_client=mock.MagicMock(),
        jitter_fn=lambda lo, hi: hi,
    )
    assert mon.next_sleep_seconds() == 33.0  # 30s floor + min(5, 30*0.1)=3.0s jitter


def test_reopened_listing_alerts_again_but_short_glitch_does_not(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    source = mock.MagicMock()
    tg = mock.MagicMock()
    tg.poll_start_requests.return_value = None
    tg.broadcast_listing.return_value = [SendResult("111", True), SendResult("999", True)]
    hub = _listing("hub")

    def cycle(listings: list[Listing]) -> int:
        # A new monitor every time proves that the counter survives restarts.
        source.fetch_listings.return_value = listings
        monitor = MagisMonitor(_config(), state_store=store, source_client=source, telegram_client=tg)
        return monitor.run_once().notified_count

    assert cycle([hub]) == 0  # baseline
    assert cycle([]) == 0
    assert cycle([hub]) == 0  # one-cycle glitch: no duplicate alert
    for _ in range(3):
        assert cycle([]) == 0
    assert cycle([hub]) == 1  # really gone, then re-opened
    assert cycle([hub]) == 0
