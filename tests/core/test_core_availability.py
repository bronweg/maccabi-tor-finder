"""Findings follow the current availability of their slot."""

from datetime import date, datetime, timedelta

import pytest
from core_helpers import T0, Env, offer
from sqlalchemy import select

from tor_finder.contracts import ProviderError
from tor_finder.core.engine import GONE_RETENTION
from tor_finder.core.models import Finding
from tor_finder.core.service import Service, ValidationError


def slot(day, hour=10):
    return datetime(2026, 12, day, hour, 0)


def rows(env):
    with env.sf() as s:
        return list(s.scalars(select(Finding).order_by(Finding.id)))


async def test_a_slot_that_stays_is_refreshed():
    env = Env()
    wid = env.add_watch()
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    (row,) = rows(env)
    assert row.last_seen_at == T0 and row.gone_at is None
    env.clock.now = T0 + timedelta(minutes=7)
    await env.engine.run_watch(wid)
    (row,) = rows(env)
    assert row.last_seen_at == T0 + timedelta(minutes=7) and row.gone_at is None
    assert len(env.telegram.sent) == 1  # refreshing is silent


async def test_a_vanished_slot_is_marked_gone_and_stays_gone_after_it_returns():
    env = Env()
    wid = env.add_watch()
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    env.clock.now = T0 + timedelta(minutes=10)
    env.provider.results = {"A": []}
    await env.engine.run_watch(wid)
    (row,) = rows(env)
    assert row.gone_at == T0 + timedelta(minutes=10) and row.last_seen_at == T0

    env.clock.now = T0 + timedelta(minutes=20)
    env.provider.results = {"A": [offer("d1", slot(5))]}  # somebody cancelled
    result = await env.engine.run_watch(wid)
    old, new = rows(env)
    assert result.new_findings == 1 and len(env.telegram.sent) == 2
    assert old.gone_at is not None and old.last_seen_at == T0  # not reopened
    assert new.gone_at is None and new.found_at == T0 + timedelta(minutes=20)
    assert new.last_seen_at == new.found_at


async def test_an_earliest_slot_that_moves_later_marks_the_old_one_gone():
    env = Env()
    wid = env.add_watch()
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    env.clock.now = T0 + timedelta(minutes=10)
    env.provider.results = {"A": [offer("d1", slot(9))]}
    result = await env.engine.run_watch(wid)
    old, new = rows(env)
    assert old.gone_at is not None and new.slot == slot(9) and new.gone_at is None
    assert result.new_findings == 1


async def test_a_later_slot_that_does_not_qualify_only_closes_the_old_finding():
    env = Env()
    wid = env.add_watch(not_later_than=date(2026, 12, 6))
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    env.provider.results = {"A": [offer("d1", slot(9))]}
    result = await env.engine.run_watch(wid)
    (old,) = rows(env)
    assert old.gone_at is not None and result.new_findings == 0


async def test_refresh_ignores_the_threshold_and_the_visit_type_filter():
    env = Env()
    wid = env.add_watch(not_later_than=date(2026, 12, 6))
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    with env.sf() as s:  # the owner tightens the watch afterwards
        watch = s.get(type(env.watch(wid)), wid)
        watch.not_later_than = date(2026, 12, 1)
        watch.visit_type = "remote"
        s.commit()
    env.clock.now = T0 + timedelta(minutes=5)
    await env.engine.run_watch(wid)
    (row,) = rows(env)
    assert row.gone_at is None and row.last_seen_at == T0 + timedelta(minutes=5)


async def test_failed_runs_change_nothing():
    env = Env()
    wid = env.add_watch(cities=("A", "B"))
    env.provider.results = {"A": [offer("d1", slot(5))], "B": []}
    await env.engine.run_watch(wid)
    before = rows(env)[0].last_seen_at

    env.clock.now = T0 + timedelta(minutes=10)
    env.provider.results = {"A": ProviderError("down"), "B": []}
    assert not (await env.engine.run_watch(wid)).ok
    # A partial failure: the city that answered no longer lists the doctor, the other failed.
    env.provider.results = {"A": [], "B": ProviderError("down")}
    assert not (await env.engine.run_watch(wid)).ok
    (row,) = rows(env)
    assert row.gone_at is None and row.last_seen_at == before


async def test_an_undelivered_finding_that_vanishes_is_never_notified():
    env = Env()
    wid = env.add_watch()
    env.provider.results = {"A": [offer("d1", slot(5))]}
    env.telegram.fail = True
    await env.engine.run_watch(wid)
    assert rows(env)[0].delivered is False and env.telegram.sent == []

    env.telegram.fail = False
    env.clock.now = T0 + timedelta(minutes=10)
    env.provider.results = {"A": []}  # taken before any channel got it
    result = await env.engine.run_watch(wid)
    assert result.new_findings == 0 and env.telegram.sent == []
    (row,) = rows(env)
    assert row.gone_at is not None and row.delivered is False

    env.provider.results = {"A": [offer("d1", slot(9))]}  # a different, later slot appears
    await env.engine.run_watch(wid)
    assert len(env.telegram.sent) == 1 and "09.12.2026" in env.telegram.sent[0][1].body
    assert "05.12.2026" not in env.telegram.sent[0][1].body
    assert [r.delivered for r in rows(env)] == [False, True]


async def test_an_undelivered_gone_row_is_not_reused_when_the_slot_returns():
    env = Env()
    wid = env.add_watch()
    env.provider.results = {"A": [offer("d1", slot(5))]}
    env.telegram.fail = True
    await env.engine.run_watch(wid)
    env.provider.results = {"A": []}
    await env.engine.run_watch(wid)
    env.telegram.fail = False
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    old, new = rows(env)
    assert old.gone_at is not None and old.delivered is False
    assert new.gone_at is None and new.delivered is True


async def test_a_finding_without_a_doctor_id_is_settled_as_gone():
    env = Env()
    wid = env.add_watch()
    with env.sf() as s:
        s.add(
            Finding(watch_id=wid, doctor_id=None, doctor_name="x", city="c", address="a",
                    visit_type="clinic", slot=slot(5), found_at=T0, delivered=True)
        )  # fmt: skip
        s.commit()
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    assert rows(env)[0].gone_at == T0


async def test_old_gone_findings_are_pruned_by_a_successful_run_only():
    env = Env()
    wid = env.add_watch()
    assert GONE_RETENTION == timedelta(days=30)
    with env.sf() as s:
        for doctor, gone in (("old", T0 - timedelta(days=31)), ("new", T0 - timedelta(days=29))):
            s.add(
                Finding(watch_id=wid, doctor_id=doctor, doctor_name=doctor, city="c",
                        address="a", visit_type="clinic", slot=slot(5), found_at=gone,
                        gone_at=gone, delivered=True)
            )  # fmt: skip
        s.commit()
    env.provider.results = {"A": ProviderError("down")}
    await env.engine.run_watch(wid)
    assert len(rows(env)) == 2
    env.provider.results = {"A": []}
    await env.engine.run_watch(wid)
    assert [r.doctor_id for r in rows(env)] == ["new"]


def make_service():
    env = Env()
    return env, Service(env.sf, env.engine, {"public": env.provider}, clock=env.clock)


async def test_list_findings_filter_and_order():
    env, svc = make_service()
    wid = env.add_watch(cities=("A",))
    env.provider.results = {"A": [offer("late", slot(9)), offer("early", slot(3))]}
    await env.engine.run_watch(wid)
    env.clock.now = T0 + timedelta(minutes=10)
    env.provider.results = {"A": [offer("late", slot(9))]}  # "early" gets taken
    await env.engine.run_watch(wid)
    env.clock.now = T0 + timedelta(minutes=20)
    env.provider.results = {"A": []}  # then "late" as well
    await env.engine.run_watch(wid)
    env.provider.results = {"A": [offer("mid", slot(6)), offer("zzz", slot(2))]}
    await env.engine.run_watch(wid)

    assert [f.doctor_id for f in svc.list_findings(state="open")] == ["zzz", "mid"]
    assert [f.doctor_id for f in svc.list_findings(state="gone")] == ["late", "early"]
    assert [f.doctor_id for f in svc.list_findings()] == ["zzz", "mid", "late", "early"]
    assert [f.doctor_id for f in svc.list_findings(state="all", limit=3)] == ["zzz", "mid", "late"]
    assert [f.doctor_id for f in svc.list_findings(state="open", limit=1)] == ["zzz"]
    assert svc.list_findings(watch_id=wid + 1, state="all") == []
    assert svc.count_findings() == {"open": 2, "gone": 2, "all": 4}
    with pytest.raises(ValidationError):
        svc.list_findings(state="nope")
