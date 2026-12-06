import asyncio
from datetime import datetime, timedelta

from core_helpers import T0, Env, offer
from sqlalchemy import select

from tor_finder.contracts import ProviderAuthError, ProviderBlockedError, ProviderError
from tor_finder.core.engine import MAX_BACKOFF, Engine
from tor_finder.core.models import DoctorState, Finding


def slot(day, hour=10):
    return datetime(2026, 12, day, hour, 0)


def states(env, wid):
    with env.sf() as s:
        return {
            (r.doctor_id, r.visit_type): (r.earliest_seen, r.notified_earliest)
            for r in s.scalars(select(DoctorState).where(DoctorState.watch_id == wid))
        }


def findings(env):
    with env.sf() as s:
        return list(s.scalars(select(Finding)))


async def test_new_finding_is_notified_and_logged():
    env = Env()
    wid = env.add_watch(cities=("A", "B"))
    env.provider.results = {
        "A": [offer("d1", slot(5, 14), city_code="A", name="ד״ר לוי")],
        "B": [offer("d2", slot(5, 9), city_code="B")],
    }
    result = await env.engine.run_watch(wid)
    assert result.ok and result.new_findings == 2
    assert len(env.telegram.sent) == 1  # one notification per run
    target, note = env.telegram.sent[0]
    assert target == "secret-telegram-target"
    assert "ד״ר לוי" in note.body and "05.12.2026 14:00" in note.body
    assert "הרצל 1" in note.body and "https://example.test/book" in note.body
    assert "in clinic" in note.body
    assert note.body.index("05.12.2026 09:00") < note.body.index("05.12.2026 14:00")
    assert len(findings(env)) == 2
    assert env.provider.calls == [("S", "A"), ("S", "B")]

    again = await env.engine.run_watch(wid)  # nothing new
    assert again.new_findings == 0 and len(env.telegram.sent) == 1


async def test_disappear_and_reappear_notifies_again():
    env = Env()
    wid = env.add_watch()
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    env.provider.results = {"A": []}
    await env.engine.run_watch(wid)
    assert states(env, wid) == {}
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    assert len(env.telegram.sent) == 2


async def test_success_schedules_next_check_with_jitter():
    env = Env()
    wid = env.add_watch(interval=10)
    await env.engine.run_watch(wid)
    w = env.watch(wid)
    delta = w.next_check_at - T0
    assert timedelta(minutes=8) <= delta <= timedelta(minutes=12)
    assert w.last_checked_at == T0 and w.status == "ok"


async def test_failure_and_recovery_notified_exactly_once():
    env = Env()
    wid = env.add_watch(interval=10)
    env.provider.results = {"A": ProviderBlockedError("challenge page")}
    for _ in range(3):
        r = await env.engine.run_watch(wid)
        assert not r.ok
    assert len(env.telegram.sent) == 1
    assert "not working" in env.telegram.sent[0][1].subject
    w = env.watch(wid)
    assert w.status == "failing" and w.fail_count == 3 and "challenge" in w.last_error

    env.provider.results = {"A": []}
    await env.engine.run_watch(wid)
    await env.engine.run_watch(wid)
    assert len(env.telegram.sent) == 2
    assert "recovered" in env.telegram.sent[1][1].subject
    w = env.watch(wid)
    assert w.status == "ok" and w.fail_count == 0 and w.last_error is None


async def test_backoff_grows_and_is_capped():
    env = Env()
    wid = env.add_watch(interval=10)
    env.provider.results = {"A": ProviderError("down")}
    delays = []
    for _ in range(8):
        await env.engine.run_watch(wid)
        delays.append(env.watch(wid).next_check_at - T0)
    assert delays[:4] == [timedelta(minutes=m) for m in (20, 40, 80, 160)]
    assert delays[4] == timedelta(minutes=320)
    assert delays[5:] == [MAX_BACKOFF] * 3
    assert MAX_BACKOFF == timedelta(hours=6)


async def test_auth_error_blocks_retries_until_reset():
    env = Env()
    wid = env.add_watch()
    env.provider.results = {"A": ProviderAuthError("bad login")}
    await env.engine.run_watch(wid)
    w = env.watch(wid)
    assert w.status == "failing" and w.retry_blocked and w.next_check_at is None
    env.clock.now = T0 + timedelta(days=3)
    assert await env.engine.tick() == 0
    assert env.provider.calls == [("S", "A")]


async def test_partial_city_failure_does_not_touch_states():
    env = Env()
    wid = env.add_watch(cities=("A", "B"))
    env.provider.results = {
        "A": [offer("d1", slot(5), city_code="A")],
        "B": [offer("d2", slot(6), city_code="B")],
    }
    await env.engine.run_watch(wid)
    before = states(env, wid)
    n_findings = len(findings(env))
    env.provider.results = {"A": [], "B": ProviderError("boom")}
    r = await env.engine.run_watch(wid)
    assert not r.ok
    assert states(env, wid) == before  # d1 not mistaken for "disappeared"
    assert len(findings(env)) == n_findings
    env.provider.results = {
        "A": [offer("d1", slot(5), city_code="A")],
        "B": [offer("d2", slot(6), city_code="B")],
    }
    await env.engine.run_watch(wid)
    # failure and recovery messages only; d1/d2 were not re-notified
    subjects = [n.subject for _, n in env.telegram.sent]
    assert len(subjects) == 3 and sum("New appointments" in s for s in subjects) == 1


async def test_one_channel_failing_does_not_block_others_or_lose_finding():
    env = Env()
    wid = env.add_watch(channels=("telegram", "email"))
    env.telegram.fail = True
    env.provider.results = {"A": [offer("d1", slot(5))]}
    r = await env.engine.run_watch(wid)
    assert r.ok
    assert len(env.email.sent) == 1 and env.telegram.sent == []
    assert len(findings(env)) == 1
    chans = {c.kind: c for c in env.profile().channels}
    assert (
        chans["telegram"].last_error
        and "secret-telegram-target" not in chans["telegram"].last_error
    )
    assert chans["email"].last_error is None
    # state was saved: the finding is not re-sent next run
    env.telegram.fail = False
    await env.engine.run_watch(wid)
    assert len(env.email.sent) == 1 and env.telegram.sent == []


async def test_disabled_channel_skipped_and_targets_not_logged(caplog):
    env = Env()
    wid = env.add_watch(channels=("telegram", "email"))
    with env.sf() as s:
        w = s.get(type(env.watch(wid)), wid)
        next(c for c in w.profile.channels if c.kind == "email").enabled = False
        s.commit()
    env.telegram.fail = True
    env.provider.results = {"A": [offer("d1", slot(5))]}
    with caplog.at_level("DEBUG"):
        await env.engine.run_watch(wid)
    assert env.email.sent == []
    assert "secret-" not in caplog.text


async def test_threshold_and_visit_type_applied_by_engine():
    from datetime import date

    env = Env()
    wid = env.add_watch(visit_type="remote", not_later_than=date(2026, 12, 6))
    from tor_finder.contracts import VisitType

    env.provider.results = {
        "A": [
            offer("d1", slot(5), visit_type=VisitType.CLINIC),
            offer("d2", slot(9), visit_type=VisitType.REMOTE),
            offer("d3", slot(4), visit_type=VisitType.REMOTE),
        ]
    }
    r = await env.engine.run_watch(wid)
    assert r.new_findings == 1 and findings(env)[0].slot == slot(4)


async def test_tick_runs_only_due_enabled_watches_in_order():
    env = Env()
    w1 = env.add_watch()
    w2 = env.add_watch()
    w3 = env.add_watch()
    with env.sf() as s:
        s.get(type(env.watch(w2)), w2).enabled = False
        s.commit()
    assert await env.engine.tick() == 2
    assert env.provider.calls == [("S", "A")] * 2
    assert await env.engine.tick() == 0  # next_check_at in the future
    env.clock.now = T0 + timedelta(hours=1)
    assert await env.engine.tick() == 2
    assert {w1, w3}  # silence unused


async def test_run_forever_wakes_every_30_seconds_until_stopped():
    env = Env()
    env.add_watch()
    stop = asyncio.Event()
    calls = []

    async def sleep(seconds):
        calls.append(seconds)
        if len(calls) == 3:
            stop.set()

    engine = Engine(env.sf, {"public": env.provider}, {}, clock=env.clock, sleep=sleep)
    await engine.run_forever(stop)
    assert calls == [30, 30, 30]
    assert len(env.provider.calls) == 1


async def test_crashing_watch_does_not_kill_the_loop():
    env = Env()
    env.add_watch()
    env.provider.results = {"A": RuntimeError("bug")}
    assert await env.engine.tick() == 1
    assert await env.engine.tick() == 0  # postponed, no hot loop


async def test_all_channels_failing_then_succeeding_retries_without_duplicate():
    env = Env()
    wid = env.add_watch(channels=("telegram", "email"))
    env.telegram.fail = env.email.fail = True
    env.provider.results = {"A": [offer("d1", slot(5))]}
    r = await env.engine.run_watch(wid)
    assert r.ok and r.new_findings == 1
    rows = findings(env)
    assert len(rows) == 1 and rows[0].delivered is False
    assert states(env, wid)[("d1", "clinic")] == (slot(5), None)

    env.telegram.fail = env.email.fail = False
    r = await env.engine.run_watch(wid)
    assert r.new_findings == 1
    rows = findings(env)
    assert len(rows) == 1 and rows[0].delivered is True
    assert len(env.telegram.sent) == 1 and len(env.email.sent) == 1
    assert states(env, wid)[("d1", "clinic")] == (slot(5), slot(5))

    await env.engine.run_watch(wid)  # delivered: no more messages
    assert len(env.telegram.sent) == 1 and len(findings(env)) == 1


async def test_no_enabled_channels_keeps_finding_undelivered_and_retries():
    env = Env()
    wid = env.add_watch(channels=())
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    await env.engine.run_watch(wid)
    rows = findings(env)
    assert len(rows) == 1 and rows[0].delivered is False
    assert states(env, wid)[("d1", "clinic")] == (slot(5), None)


async def test_missing_notifier_kind_counts_as_undelivered():
    env = Env()
    wid = env.add_watch()
    engine = Engine(env.sf, {"public": env.provider}, {}, clock=env.clock)
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await engine.run_watch(wid)
    assert findings(env)[0].delivered is False
    assert states(env, wid)[("d1", "clinic")][1] is None


async def test_partial_success_counts_as_delivered():
    env = Env()
    wid = env.add_watch(channels=("telegram", "email"))
    env.telegram.fail = True
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    rows = findings(env)
    assert len(rows) == 1 and rows[0].delivered is True
    assert states(env, wid)[("d1", "clinic")] == (slot(5), slot(5))
    chans = {c.kind: c for c in env.profile().channels}
    assert chans["telegram"].last_error and chans["email"].last_error is None
    env.telegram.fail = False
    await env.engine.run_watch(wid)
    assert env.telegram.sent == [] and len(env.email.sent) == 1


class SlowProvider:
    """A provider whose search takes ``seconds`` of (fake) clock time."""

    name = "public"

    def __init__(self, env, seconds):
        self.env, self.seconds = env, seconds
        self.running = 0
        self.max_running = 0
        self.calls = 0

    async def search(self, specialty_code, city_code):
        self.calls += 1
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        await asyncio.sleep(0)  # let a competing run start, if the engine allowed it
        self.env.clock.now += timedelta(seconds=self.seconds)
        self.running -= 1
        return []


async def test_slow_run_at_a_one_minute_interval_is_scheduled_from_its_end():
    env = Env()
    slow = SlowProvider(env, seconds=200)  # takes 3 min 20 s, the interval is 1 minute
    env.engine._providers = {"public": slow}
    wid = env.add_watch(interval=1)
    await env.engine.run_watch(wid)
    w = env.watch(wid)
    end = T0 + timedelta(seconds=200)
    assert w.last_checked_at == T0  # when the check started
    assert end + timedelta(seconds=48) <= w.next_check_at <= end + timedelta(seconds=72)
    assert await env.engine.tick() == 0  # not overdue: nothing queued behind the slow run
    assert slow.calls == 1
    env.clock.now = w.next_check_at
    assert await env.engine.tick() == 1 and slow.calls == 2


async def test_failed_slow_run_backs_off_from_its_end_too():
    env = Env()
    env.provider.results = {"A": ProviderError("down")}
    env.engine._providers = {"public": env.provider}
    wid = env.add_watch(interval=1)
    original = env.provider.search

    async def slow_failure(*args):
        env.clock.now += timedelta(minutes=5)
        return await original(*args)

    env.provider.search = slow_failure
    await env.engine.run_watch(wid)
    assert env.watch(wid).next_check_at == T0 + timedelta(minutes=5) + timedelta(minutes=2)


async def test_runs_of_one_watch_never_overlap():
    env = Env()
    slow = SlowProvider(env, seconds=5)
    env.engine._providers = {"public": slow}
    wid = env.add_watch(interval=1)
    await asyncio.gather(env.engine.run_watch(wid), env.engine.run_watch(wid), env.engine.tick())
    assert slow.max_running == 1


def test_minimum_interval_is_one_minute_and_the_default_stays_ten():
    from tor_finder.core.models import DEFAULT_INTERVAL_MINUTES, MIN_INTERVAL_MINUTES

    assert MIN_INTERVAL_MINUTES == 1 and DEFAULT_INTERVAL_MINUTES == 10


async def test_doctor_filter_creates_and_notifies_only_the_chosen_doctors_findings():
    env = Env()
    wid = env.add_watch(cities=("A", "B"), doctors=(("900", "ד״ר לוי"),))
    env.provider.results = {
        "A": [
            offer("900-1", slot(5, 14), city_code="A", name="ד״ר לוי", employee_id="900"),
            offer("901-1", slot(4, 9), city_code="A", name="ד״ר אחר", employee_id="901"),
        ],
        # the same person at another clinic (another doctor_id, no refs): still hers
        "B": [offer("900-2", slot(6, 9), city_code="B", name="ד״ר לוי")],
    }
    result = await env.engine.run_watch(wid)
    assert result.ok and result.new_findings == 2
    assert sorted(f.doctor_id for f in findings(env)) == ["900-1", "900-2"]
    assert len(env.telegram.sent) == 1
    body = env.telegram.sent[0][1].body
    assert "ד״ר לוי" in body and "ד״ר אחר" not in body
    assert set(states(env, wid)) == {("900-1", "clinic"), ("900-2", "clinic")}


async def test_watch_without_doctor_filter_still_sees_everybody():
    env = Env()
    wid = env.add_watch()
    env.provider.results = {
        "A": [
            offer("900-1", slot(5), employee_id="900"),
            offer("901-1", slot(6), employee_id="901"),
        ]
    }
    assert (await env.engine.run_watch(wid)).new_findings == 2


async def test_doctor_filter_hides_a_doctor_who_is_not_chosen_even_with_an_earlier_slot():
    env = Env()
    wid = env.add_watch(doctors=(("900", "ד״ר לוי"),))
    env.provider.results = {"A": [offer("901-1", slot(2), employee_id="901")]}
    result = await env.engine.run_watch(wid)
    assert result.ok and result.new_findings == 0
    assert env.telegram.sent == [] and findings(env) == []
