"""Notifications go to the destinations of the watch's own profile."""

from datetime import datetime

from core_helpers import Env, offer
from sqlalchemy import select

from tor_finder.core.models import Channel, Finding
from tor_finder.core.service import Service


def slot(day, hour=10):
    return datetime(2026, 12, day, hour, 0)


def retarget(env, profile_id, kind, target):
    with env.sf() as s:
        channel = next(
            c for c in s.get(type(env.profile(1)), profile_id).channels if c.kind == kind
        )
        channel.target = target
        s.commit()


async def test_a_watch_notifies_exactly_its_profiles_enabled_destinations():
    env = Env()
    mine = env.add_watch(channels=("telegram", "email"))  # profile 1
    other = env.add_watch(channels=("telegram",))  # profile 2
    retarget(env, 1, "telegram", "chat-of-profile-1")
    retarget(env, 1, "email", "me@example.org")
    retarget(env, 2, "telegram", "chat-of-profile-2")
    with env.sf() as s:  # profile 1 has a third destination that is switched off
        s.add(Channel(profile_id=1, name="t", kind="telegram", target="muted", enabled=False))
        s.commit()
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(mine)
    assert [t for t, _ in env.telegram.sent] == ["chat-of-profile-1"]
    assert [t for t, _ in env.email.sent] == ["me@example.org"]
    env.telegram.sent.clear(), env.email.sent.clear()
    await env.engine.run_watch(other)
    assert [t for t, _ in env.telegram.sent] == ["chat-of-profile-2"] and env.email.sent == []


async def test_two_watches_of_one_profile_share_its_destinations():
    env = Env()
    first = env.add_watch(channels=("telegram",))
    second = env.add_watch(profile_id=1, cities=("B",))
    env.provider.results = {"A": [offer("d1", slot(5))], "B": [offer("d2", slot(6), city_code="B")]}
    await env.engine.run_watch(first)
    await env.engine.run_watch(second)
    assert len(env.telegram.sent) == 2 and {t for t, _ in env.telegram.sent} == {
        "secret-telegram-target"
    }


async def test_each_destination_keeps_its_own_language():
    env = Env()
    wid = env.add_watch(channels=("telegram", "email"), languages={"telegram": "he", "email": "ru"})
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    from tor_finder.i18n import translate

    header = lambda lang: translate("notify", lang, "findings_header", label="").strip()
    assert header("he") in env.telegram.sent[0][1].body
    assert header("ru") in env.email.sent[0][1].body and header("ru") != header("he")


async def test_a_profile_without_destinations_logs_findings_and_retries_when_one_is_added():
    env = Env()
    wid = env.add_watch(channels=())
    env.provider.results = {"A": [offer("d1", slot(5))]}
    result = await env.engine.run_watch(wid)
    assert result.ok and result.new_findings == 1
    with env.sf() as s:
        (row,) = s.scalars(select(Finding))
        assert row.delivered is False
    # a destination is added later: the finding is reported by the next run, without a duplicate row
    svc = Service(env.sf, env.engine, {"public": env.provider}, clock=env.clock)
    svc.create_channel(1, "telegram", "4242")
    again = await env.engine.run_watch(wid)
    assert again.new_findings == 1 and [t for t, _ in env.telegram.sent] == ["4242"]
    with env.sf() as s:
        (row,) = s.scalars(select(Finding))
        assert row.delivered is True
    third = await env.engine.run_watch(wid)
    assert third.new_findings == 0 and len(env.telegram.sent) == 1


async def test_removing_the_last_destination_is_noticed_by_the_next_finding():
    env = Env()
    wid = env.add_watch()
    svc = Service(env.sf, env.engine, {"public": env.provider}, clock=env.clock)
    svc.delete_channel(env.profile().channels[0].id)
    env.provider.results = {"A": [offer("d1", slot(5))]}
    await env.engine.run_watch(wid)
    assert env.telegram.sent == []
    with env.sf() as s:
        assert s.scalars(select(Finding)).one().delivered is False
