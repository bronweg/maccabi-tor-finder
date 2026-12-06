"""Watch execution: search, decide, persist, notify, back off, loop."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from tor_finder.contracts import (
    AppointmentProvider,
    Notification,
    Notifier,
    Offer,
    ProviderAuthError,
    ProviderError,
    SlotDetailProvider,
    VisitType,
)
from tor_finder.core.decision import (
    DETAIL_MEMBER,
    DETAIL_SINGLE,
    DETAIL_UNAVAILABLE,
    DoctorSnapshot,
    NewFinding,
    StateKey,
    decide,
    filter_offers_by_doctors,
    state_key,
)
from tor_finder.core.messages import (
    render_failing,
    render_findings,
    render_member_login_failed,
    render_recovered,
)
from tor_finder.core.models import (
    DETAIL_PROVIDER,
    HYBRID_PROVIDER,
    PUBLIC_PROVIDER,
    Channel,
    DoctorState,
    Finding,
    Watch,
    WatchStatus,
)
from tor_finder.i18n import normalize_language

logger = logging.getLogger(__name__)

TICK_SECONDS = 30
MAX_BACKOFF = timedelta(hours=6)
JITTER = 0.2
_MAX_ERROR_LEN = 200
# Findings that are no longer available are kept this long for the log, then deleted
# during a successful run (so the table cannot grow without bound).
GONE_RETENTION = timedelta(days=30)
MAX_DETAIL_FETCHES = 3  # member-portal lookups per run; keeps the portal traffic low

Clock = Callable[[], datetime]
Sleep = Callable[[float], Awaitable[None]]


def israel_now() -> datetime:
    """Naive Israel local time."""
    return datetime.now(ZoneInfo("Asia/Jerusalem")).replace(tzinfo=None)


@dataclass
class _DetailOutcome:
    """What happened to the member-portal lookups of one run."""

    attempted: bool = False
    error: Exception | None = None  # the first failure; later lookups are skipped after it

    @property
    def auth_failed(self) -> bool:
        return isinstance(self.error, ProviderAuthError)


@dataclass(frozen=True)
class RunResult:
    ok: bool
    new_findings: int = 0
    error: str | None = None


def watch_label(watch: Watch) -> str:
    return f"{watch.profile.name}: {watch.specialty_name}"


def format_findings(watch: Watch, findings: list[NewFinding], lang: str = "en") -> Notification:
    """Notification text for the new findings of one run, in ``lang``."""
    return render_findings(watch_label(watch), findings, lang)


def _short_error(exc: BaseException, hide: str | None = None) -> str:
    """One-line error text. ``hide`` (a secret name) is masked: a provider may quote it."""
    text = f"{type(exc).__name__}: {exc}".strip()
    if hide:
        text = text.replace(hide, "***")
    return text[:_MAX_ERROR_LEN]


class Engine:
    """Runs watches. Sessions are created per call from ``session_factory``.

    ``providers`` is keyed by watch.provider, ``notifiers`` by channel.kind.
    ``clock`` returns naive Israel time; ``sleep`` and ``rng`` are injectable.
    ``detail_providers`` (keyed ``"member"``) serves hybrid watches: after the public
    search finds something new, it is asked for every free slot of those doctors, at most
    ``max_detail_fetches`` times per run.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        providers: dict[str, AppointmentProvider],
        notifiers: dict[str, Notifier],
        clock: Clock = israel_now,
        sleep: Sleep = asyncio.sleep,
        rng: random.Random | None = None,
        detail_providers: dict[str, SlotDetailProvider] | None = None,
        max_detail_fetches: int = MAX_DETAIL_FETCHES,
    ) -> None:
        self._session_factory = session_factory
        self._providers = providers
        self._notifiers = notifiers
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._detail_providers = detail_providers or {}
        self._max_detail_fetches = max_detail_fetches
        self._run_locks: dict[int, asyncio.Lock] = {}  # a watch never runs twice at once

    # ------------------------------------------------------------------ run

    async def run_watch(self, watch_id: int) -> RunResult:
        """Check one watch now, regardless of its schedule or enabled flag.

        Runs of the same watch are serialised, so a slow run cannot overlap a manual one. The
        next check is scheduled from the *end* of the run, so a run that outlasts the interval
        never leaves the watch overdue (and never queues a second run right behind it).
        """
        async with self._run_locks.setdefault(watch_id, asyncio.Lock()):
            return await self._run_watch_locked(watch_id)

    async def _run_watch_locked(self, watch_id: int) -> RunResult:
        with self._session_factory() as session:
            watch = session.get(Watch, watch_id)
            if watch is None:
                raise LookupError(f"watch {watch_id} not found")
            now = self._clock()
            try:
                offers = await self._search_all(watch)
            except ProviderError as exc:
                return await self._handle_failure(session, watch, exc, now)
            return await self._handle_success(session, watch, offers, now)

    async def _search_all(self, watch: Watch) -> list[Offer]:
        # A hybrid watch detects through the public directory like a public one.
        key = PUBLIC_PROVIDER if watch.provider == HYBRID_PROVIDER else watch.provider
        provider = self._providers.get(key)
        if provider is None:
            raise ProviderError(f"provider {watch.provider!r} is not configured")
        offers: list[Offer] = []
        # Any failing city fails the whole run: no partial results are used.
        for city in watch.cities:
            offers.extend(await provider.search(watch.specialty_code, city["code"]))
        return filter_offers_by_doctors(offers, [d["id"] for d in watch.doctors or []])

    async def _handle_success(
        self, session: Session, watch: Watch, offers: list[Offer], now: datetime
    ) -> RunResult:
        rows = {
            (row.doctor_id, row.visit_type): row
            for row in session.scalars(select(DoctorState).where(DoctorState.watch_id == watch.id))
        }
        states = {
            key: DoctorSnapshot(row.earliest_seen, row.notified_earliest)
            for key, row in rows.items()
        }
        result = decide(
            offers,
            states,
            visit_type=watch.visit_type,
            not_later_than=watch.not_later_than,
            city_order=[city["code"] for city in watch.cities],
        )
        new_findings = list(result.new_findings)
        outcome = _DetailOutcome()
        if watch.provider == HYBRID_PROVIDER:
            new_findings, outcome = await self._add_details(watch, new_findings)
        # Only reached after a fully successful search (a failing city fails the whole run).
        self._reconcile_findings(session, watch, offers, now)
        recovered = watch.status == WatchStatus.FAILING.value
        if recovered:
            label = watch_label(watch)
            await self._notify(watch, lambda lang: render_recovered(label, lang))

        # Findings are logged first; an undelivered one is reused on retry.
        rows_by_finding = [(f, self._finding_row(session, watch, f, now)) for f in new_findings]
        updated = dict(result.updated_states)
        if new_findings:
            label = watch_label(watch)
            delivered = await self._notify(
                watch, lambda lang: render_findings(label, new_findings, lang)
            )
            for finding, row in rows_by_finding:
                row.delivered = row.delivered or delivered
                if not delivered:
                    # Keep the notified value as it was so the next run retries.
                    key = state_key(finding.offer)
                    previous = states.get(key)
                    updated[key] = DoctorSnapshot(
                        updated[key].earliest_seen, previous.notified if previous else None
                    )
        if outcome.auth_failed:
            # After the alert, so that a login problem can never delay or replace it.
            profile_name = watch.profile.name
            await self._notify(watch, lambda lang: render_member_login_failed(profile_name, lang))
        self._persist_states(session, watch, rows, updated)
        watch.status = WatchStatus.OK.value
        watch.fail_count = 0
        watch.last_error = None
        watch.retry_blocked = False
        watch.last_checked_at = now
        watch.next_check_at = self._clock() + self._jittered_interval(watch)  # from the run's end
        session.commit()
        logger.info("watch %s checked: %d new findings", watch.id, len(new_findings))
        return RunResult(ok=True, new_findings=len(new_findings))

    # ------------------------------------------------------- hybrid details

    async def _add_details(
        self, watch: Watch, findings: list[NewFinding]
    ) -> tuple[list[NewFinding], _DetailOutcome]:
        """Ask the member portal for all slots of in-clinic findings (earliest first).

        Never raises for provider problems: a finding that cannot be enriched keeps its
        public slot and is marked so that the notification says why. The first failure
        ends the lookups of this run. Updates the watch's detail counters and, on an
        authentication failure, blocks the profile's member login.
        """
        profile = watch.profile
        provider = self._detail_providers.get(DETAIL_PROVIDER)
        outcome = _DetailOutcome()
        fetched = 0
        result: list[NewFinding] = []
        for finding in findings:
            if finding.offer.visit_type != VisitType.CLINIC:
                result.append(replace(finding, detail=DETAIL_SINGLE))
                continue
            if profile.member_login_blocked or outcome.error is not None:
                result.append(replace(finding, detail=DETAIL_UNAVAILABLE))
                continue
            if fetched >= self._max_detail_fetches:
                result.append(replace(finding, detail=DETAIL_SINGLE))
                continue
            fetched += 1
            outcome.attempted = True
            try:
                if provider is None:
                    raise ProviderError("member slot provider is not configured")
                if not profile.credentials_secret:
                    raise ProviderError("the profile has no member login secret name")
                slots = await provider.fetch_slots(profile.credentials_secret, finding.offer)
            except Exception as exc:  # noqa: BLE001 - a detail failure must never lose the alert
                # ProviderError (incl. blocked and auth errors) is the expected case; a bug in
                # the detail provider is handled the same way.
                outcome.error = exc
                result.append(replace(finding, detail=DETAIL_UNAVAILABLE))
                continue
            wanted = tuple(
                sorted(
                    s
                    for s in slots
                    if watch.not_later_than is None or s.date() <= watch.not_later_than
                )
            )
            if wanted:
                result.append(replace(finding, detail=DETAIL_MEMBER, member_slots=wanted))
            else:
                result.append(replace(finding, detail=DETAIL_SINGLE))

        if outcome.error is None:
            if outcome.attempted:
                watch.detail_fail_count = 0
                watch.detail_last_error = None
        else:
            watch.detail_fail_count += 1
            watch.detail_last_error = _short_error(outcome.error, profile.credentials_secret)
            logger.warning(
                "watch %s: slot details unavailable (%s), failures in a row: %d",
                watch.id,
                type(outcome.error).__name__,
                watch.detail_fail_count,
            )
            if outcome.auth_failed:
                profile.member_login_blocked = True
                profile.member_last_error = _short_error(outcome.error, profile.credentials_secret)
                logger.warning("profile %s: member login blocked", profile.id)
        return result, outcome

    @staticmethod
    def _reconcile_findings(
        session: Session, watch: Watch, offers: list[Offer], now: datetime
    ) -> None:
        """Mark open findings of the watch as still available or gone; prune old gone ones.

        An open finding is still available when the doctor has an offer of its visit type
        whose earliest slot equals the finding's slot. This ignores the notification
        threshold, the watch's visit type filter and delivery. A gone finding is never
        reopened: a returning slot becomes a new finding through ``decide``. A finding
        without a doctor id (written before ids were stored) cannot be confirmed and is
        therefore marked gone.
        """
        current: dict[StateKey, datetime] = {}
        for offer in offers:
            if offer.slots:
                key = state_key(offer)
                earliest = min(offer.slots)
                current[key] = min(current.get(key, earliest), earliest)
        for row in session.scalars(
            select(Finding).where(Finding.watch_id == watch.id, Finding.gone_at.is_(None))
        ):
            if (
                row.doctor_id is not None
                and current.get((row.doctor_id, row.visit_type)) == row.slot
            ):
                row.last_seen_at = now
            else:
                row.gone_at = now
        session.execute(delete(Finding).where(Finding.gone_at < now - GONE_RETENTION))

    @staticmethod
    def _finding_row(session: Session, watch: Watch, finding: NewFinding, now: datetime) -> Finding:
        offer = finding.offer
        row = session.scalars(
            select(Finding).where(
                Finding.watch_id == watch.id,
                Finding.doctor_id == offer.doctor_id,
                Finding.visit_type == offer.visit_type.value,
                Finding.slot == finding.slot,
                Finding.delivered.is_(False),
                Finding.gone_at.is_(None),  # a gone row is never reopened
            )
        ).first()
        extra = sorted(s for s in finding.member_slots if s != finding.slot)
        extra_slots = [s.isoformat() for s in extra] or None
        if row is not None:
            row.extra_slots = extra_slots
        if row is None:
            row = Finding(
                watch_id=watch.id,
                doctor_id=offer.doctor_id,
                doctor_name=offer.doctor_name,
                city=offer.city_name,
                address=offer.address,
                visit_type=offer.visit_type.value,
                slot=finding.slot,
                booking_url=offer.booking_url,
                found_at=now,
                last_seen_at=now,
                delivered=False,
                extra_slots=extra_slots,
            )
            session.add(row)
        return row

    @staticmethod
    def _persist_states(
        session: Session,
        watch: Watch,
        rows: dict[StateKey, DoctorState],
        updated: dict[StateKey, DoctorSnapshot],
    ) -> None:
        for key, snapshot in updated.items():
            row = rows.get(key)
            if snapshot.earliest_seen is None:  # doctor disappeared
                if row is not None:
                    session.delete(row)
                continue
            if row is None:
                session.add(
                    DoctorState(
                        watch_id=watch.id,
                        doctor_id=key[0],
                        visit_type=key[1],
                        earliest_seen=snapshot.earliest_seen,
                        notified_earliest=snapshot.notified,
                    )
                )
            else:
                row.earliest_seen = snapshot.earliest_seen
                row.notified_earliest = snapshot.notified

    async def _handle_failure(
        self, session: Session, watch: Watch, exc: ProviderError, now: datetime
    ) -> RunResult:
        was_failing = watch.status == WatchStatus.FAILING.value
        error = _short_error(exc)
        watch.status = WatchStatus.FAILING.value
        watch.fail_count += 1
        watch.last_error = error
        watch.last_checked_at = now
        if isinstance(exc, ProviderAuthError):
            watch.retry_blocked = True
            watch.next_check_at = None
        else:
            watch.next_check_at = self._clock() + self.backoff_delay(
                watch.interval_minutes, watch.fail_count
            )
        session.commit()
        logger.warning(
            "watch %s failed (%s), fail_count=%d", watch.id, type(exc).__name__, watch.fail_count
        )
        if not was_failing:
            label = watch_label(watch)
            await self._notify(watch, lambda lang: render_failing(label, error, lang))
            session.commit()
        return RunResult(ok=False, error=error)

    @staticmethod
    def backoff_delay(interval_minutes: int, fail_count: int) -> timedelta:
        """interval * 2**fail_count, capped at 6 hours."""
        delay = timedelta(minutes=interval_minutes) * (2 ** min(fail_count, 30))
        return min(delay, MAX_BACKOFF)

    def _jittered_interval(self, watch: Watch) -> timedelta:
        factor = self._rng.uniform(1 - JITTER, 1 + JITTER)
        return timedelta(minutes=watch.interval_minutes * factor)

    # --------------------------------------------------------------- notify

    async def _notify(self, watch: Watch, render: Callable[[str], Notification]) -> bool:
        """Send to every enabled destination of the watch's profile, each in its own language.

        ``render(lang)`` is called once per language used in this call. One
        failing channel does not stop the rest. Returns True if at least one
        channel accepted the message. Channel ``last_error`` changes are left
        for the caller to commit.
        """
        rendered: dict[str, Notification] = {}
        delivered = False
        for channel in watch.profile.channels:
            if not channel.enabled:
                continue
            lang = normalize_language(channel.language)
            if lang not in rendered:
                rendered[lang] = render(lang)
            if await self._send(channel, rendered[lang]):
                delivered = True
        return delivered

    async def _send(self, channel: Channel, notification: Notification) -> bool:
        notifier = self._notifiers.get(channel.kind)
        try:
            if notifier is None:
                raise RuntimeError(f"no notifier for kind {channel.kind!r}")
            await notifier.send(channel.target, notification)
        except Exception as exc:  # noqa: BLE001 - one broken channel must not stop the others
            message = _short_error(exc).replace(channel.target, "***")
            channel.last_error = message
            logger.warning("delivery to channel %s failed (%s)", channel.id, type(exc).__name__)
            return False
        channel.last_error = None
        return True

    # ----------------------------------------------------------------- loop

    async def tick(self) -> int:
        """Run every enabled watch that is due, one after another. Returns runs made."""
        now = self._clock()
        with self._session_factory() as session:
            due = list(
                session.scalars(
                    select(Watch.id)
                    .where(
                        Watch.enabled.is_(True),
                        Watch.retry_blocked.is_(False),
                        (Watch.next_check_at.is_(None)) | (Watch.next_check_at <= now),
                    )
                    .order_by(Watch.id)
                )
            )
        for watch_id in due:
            try:
                await self.run_watch(watch_id)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive; do not log details
                logger.error("watch %s crashed (%s)", watch_id, type(exc).__name__)
                self._postpone(watch_id)
        return len(due)

    def _postpone(self, watch_id: int) -> None:
        with self._session_factory() as session:
            watch = session.get(Watch, watch_id)
            if watch is not None:
                watch.next_check_at = self._clock() + self._jittered_interval(watch)
                session.commit()

    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        """Wake every 30 seconds and run due watches until ``stop`` is set."""
        while stop is None or not stop.is_set():
            await self.tick()
            await self._sleep(TICK_SECONDS)
