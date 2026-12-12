"""Polling loop for Magis Housing Bot with clean start/stop and delivery guarantees."""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from magisbot.config import MIN_CHECK_INTERVAL, Config
from magisbot.source import Listing, MagisClient, MagisError, filter_listings
from magisbot.state import BotState, StateStore
from magisbot.telegram import TelegramClient

logger = logging.getLogger("magisbot.monitor")


@dataclass(frozen=True)
class PollReport:
    """Summary of a single poll cycle (useful for diagnostics and tests)."""

    ok: bool
    baselined: bool = False
    fetched_count: int = 0
    matched_count: int = 0
    notified_count: int = 0
    error: str = ""


class MagisMonitor:
    """Monitors magisrealestate.com/for-rent and delivers new listings to Telegram."""

    def __init__(
        self,
        config: Config,
        *,
        state_store: StateStore,
        source_client: MagisClient | None = None,
        telegram_client: TelegramClient | None = None,
        stop_event: threading.Event | None = None,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.config = config
        self.state_store = state_store
        self.stop_event = stop_event or threading.Event()
        self.source = source_client or MagisClient()
        self.telegram = telegram_client or TelegramClient(
            config.telegram_token,
            stop_event=self.stop_event,
        )
        self._jitter_fn = jitter_fn
        self._scrape_failing = False
        self._state: BotState = self.state_store.load()

    def stop(self) -> None:
        """Signal the polling loop to stop promptly."""
        logger.info("Stopping Magis monitor...")
        self.stop_event.set()

    def _note_fetch_failure(self, exc: Exception) -> None:
        msg = str(exc)
        logger.error("Fetch failed: %s", msg)
        if not self._scrape_failing:
            self._scrape_failing = True
            self.telegram.send_admin_notice(
                self.config.admin_chat_id,
                "Magis Housing Bot — Fetch Error",
                f"Failed to check Magis Real Estate ({self.config.location_summary()}):\n{msg}\n\n"
                "You will be notified once monitoring recovers.",
            )

    def _note_fetch_recovery(self) -> None:
        if self._scrape_failing:
            self._scrape_failing = False
            logger.info("Magis monitor recovered — fetching is working again.")
            self.telegram.send_admin_notice(
                self.config.admin_chat_id,
                "Magis Housing Bot — Recovered",
                f"Fetching Magis Real Estate ({self.config.location_summary()}) is working again.",
            )

    def _deliver_listing(self, listing: Listing, targets: list[str], scope_key: str) -> tuple[bool, bool]:
        """Deliver one listing to recipients who haven't received it yet.

        Returns (notified_at_least_one_now, state_dirty).
        """
        scope = self._state.scope(scope_key)
        already = scope.delivered_to(listing.url)
        pending = [cid for cid in targets if cid not in already]

        if not pending:
            if already:
                scope.mark_seen(listing.url)
                return False, True
            return False, False

        results = self.telegram.broadcast_listing(listing, pending)
        succeeded = [r.chat_id for r in results if r.ok]
        transient_failures = [r.chat_id for r in results if not r.ok and not r.permanent_error]

        dirty = False
        if succeeded:
            scope.record_delivery(listing.url, succeeded)
            dirty = True

        total_delivered = scope.delivered_to(listing.url)
        if total_delivered and not transient_failures:
            scope.mark_seen(listing.url)
            dirty = True
        elif not total_delivered:
            logger.warning(
                "Delivery failed for all recipients on '%s'; leaving unseen to retry next cycle.",
                listing.title,
            )
        else:
            logger.warning(
                "Partial delivery for '%s' (%d succeeded, %d will retry next cycle).",
                listing.title,
                len(total_delivered),
                len(transient_failures),
            )

        return bool(succeeded), dirty

    def run_once(self) -> PollReport:
        """Execute one fetch-diff-notify cycle and check for /start requests."""
        scope_key = self.config.location_scope_key()
        scope = self._state.scope(scope_key)
        dirty = False

        try:
            listings = self.source.fetch_listings(
                locations=self.config.locations,
                all_locations=self.config.all_locations,
                only_available=True,
            )
        except MagisError as exc:
            self._note_fetch_failure(exc)
            self._poll_registrations()
            return PollReport(ok=False, error=str(exc))

        self._note_fetch_recovery()

        # First run for this location scope: baseline current listings and do not flood.
        if not scope.initialized:
            for item in listings:
                if item.is_available:
                    scope.mark_seen(item.url)
            scope.initialized = True
            self.state_store.save(self._state)

            interval = max(MIN_CHECK_INTERVAL, int(self.config.check_interval))
            summary = (
                f"Watching: {self.config.location_summary()}\n"
                f"Interval: every {interval}s\n"
                f"Baseline recorded: {len(listings)} current listing(s) (no flood sent).\n"
                "You will be alerted as soon as a new residence appears."
            )
            logger.info(
                "Baseline recorded for %s: %d listing(s).",
                self.config.location_summary(),
                len(listings),
            )
            self.telegram.send_admin_notice(
                self.config.admin_chat_id,
                "Magis Housing Bot Started",
                summary,
            )
            self._poll_registrations()
            return PollReport(
                ok=True,
                baselined=True,
                fetched_count=len(listings),
                matched_count=0,
                notified_count=0,
            )

        matched = filter_listings(
            listings,
            max_price=self.config.max_price,
            min_size=self.config.min_size,
            excluded_keywords=self.config.excluded_keywords,
            include_unavailable=False,
        )

        targets = self.config.all_recipient_ids()
        notified = 0
        for item in matched:
            if scope.is_seen(item.url):
                continue
            logger.info("New listing found: %s | %s | %s", item.title, item.price_text, item.url)
            sent_any, changed = self._deliver_listing(item, targets, scope_key)
            if sent_any:
                notified += 1
            if changed:
                dirty = True

        # Forget homes that stayed unavailable, so a later re-opening is reported.
        if scope.update_presence({item.url for item in listings if item.is_available}):
            dirty = True

        if dirty:
            self.state_store.save(self._state)

        self._poll_registrations()
        return PollReport(
            ok=True,
            baselined=False,
            fetched_count=len(listings),
            matched_count=len(matched),
            notified_count=notified,
        )

    def _poll_registrations(self) -> None:
        new_offset = self.telegram.poll_start_requests(
            offset=self._state.update_offset,
            admin_chat_id=self.config.admin_chat_id,
            known_chat_ids=self.config.all_recipient_ids(),
        )
        if new_offset != self._state.update_offset:
            self._state.update_offset = new_offset
            self.state_store.save(self._state)

    def next_sleep_seconds(self) -> float:
        """Compute sleep interval with enforced minimum and small random jitter."""
        base = max(MIN_CHECK_INTERVAL, int(self.config.check_interval))
        max_jitter = min(5.0, base * 0.1)
        jitter = max(0.0, float(self._jitter_fn(0.0, max_jitter)))
        return base + jitter

    def run(self) -> None:
        """Run the polling loop until stop() is called."""
        self.config.validate(require_telegram=True, require_locations=True)
        interval = max(MIN_CHECK_INTERVAL, int(self.config.check_interval))
        scope = self._state.scope(self.config.location_scope_key())

        logger.info(
            "Magis Housing Bot started — watching %s every %ds (state: %s).",
            self.config.location_summary(),
            interval,
            "resumed" if scope.initialized else "initial baseline",
        )

        # On restart with existing baseline, send a single resume notice.
        if scope.initialized:
            self.telegram.send_admin_notice(
                self.config.admin_chat_id,
                "Magis Housing Bot Resumed",
                f"Watching: {self.config.location_summary()}\n"
                f"Interval: every {interval}s\n"
                f"Previously seen listings loaded: {len(scope.seen)}",
            )

        while not self.stop_event.is_set():
            cycle_start = time.monotonic()
            try:
                self.run_once()
            except Exception as exc:  # one bad page or a full disk must not end a 24/7 monitor
                logger.exception("Unexpected error in this cycle; retrying on the next one.")
                self._note_fetch_failure(exc)
            if self.stop_event.is_set():
                break
            elapsed = time.monotonic() - cycle_start
            wait_for = max(0.0, self.next_sleep_seconds() - elapsed)
            self.stop_event.wait(timeout=wait_for)

        logger.info("Magis Housing Bot stopped.")
