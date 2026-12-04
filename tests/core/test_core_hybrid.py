"""Hybrid mode of the engine, with a fake slot-detail provider."""

from datetime import date, datetime

from core_helpers import Env, offer
from sqlalchemy import select

from tor_finder.contracts import (
    ProviderAuthError,
    ProviderBlockedError,
    ProviderError,
    VisitType,
)
from tor_finder.core.models import Finding
from tor_finder.core.service import Service


def slot(day, hour=10, minute=0):
    return datetime(2026, 12, day, hour, minute)


def hybrid_env(**kw):
    env = Env()
    wid = env.add_watch(provider="hybrid", secret="member_dana", **kw)
    return env, wid


def all_findings(env):
    with env.sf() as s:
        return list(s.scalars(select(Finding).order_by(Finding.id)))


def bodies(env):
    return [note.body for _, note in env.telegram.sent]


async def test_member_slots_are_listed_grouped_by_day():
    env, wid = hybrid_env()
    env.provider.results = {"A": [offer("d1", slot(5, 9))]}
    env.detail.slots = {"d1": (slot(5, 9), slot(5, 11, 30), slot(7, 8, 15))}
    result = await env.engine.run_watch(wid)
    assert result.ok and result.new_findings == 1
    assert env.detail.calls == [("member_dana", "d1")]
    body = bodies(env)[0]
    assert "05.12.2026: 09:00, 11:30" in body and "07.12.2026: 08:15" in body
    assert body.index("05.12.2026") < body.index("07.12.2026")
    assert "member portal" in body and "Only the earliest slot" not in body
    row = all_findings(env)[0]
    assert row.slot == slot(5, 9)  # the decisive slot is still the public one
    assert row.extra_slots == [slot(5, 11, 30).isoformat(), slot(7, 8, 15).isoformat()]
    assert env.watch(wid).status == "ok" and env.watch(wid).detail_fail_count == 0
    again = await env.engine.run_watch(wid)  # de-duplication is unchanged
    assert again.new_findings == 0 and len(env.detail.calls) == 1


async def test_long_lists_are_cut_at_ten_slots_with_a_more_line():
    env, wid = hybrid_env()
    env.provider.results = {"A": [offer("d1", slot(5, 8))]}
    env.detail.slots = {"d1": tuple(slot(5, 8 + i) for i in range(12))}
    await env.engine.run_watch(wid)
    body = bodies(env)[0]
    assert (
        "05.12.2026: 08:00, 09:00, 10:00, 11:00, 12:00, 13:00, 14:00, 15:00, 16:00, 17:00" in body
    )
    assert "18:00" not in body and "...and 2 more" in body
    assert len(all_findings(env)[0].extra_slots) == 11  # everything is kept for the web page


async def test_member_slots_are_filtered_by_the_threshold():
    env, wid = hybrid_env(not_later_than=date(2026, 12, 6))
    env.provider.results = {"A": [offer("d1", slot(5, 9))]}
    env.detail.slots = {"d1": (slot(5, 9), slot(6, 23, 59), slot(7, 8), slot(20, 8))}
    await env.engine.run_watch(wid)
    body = bodies(env)[0]
    assert "06.12.2026: 23:59" in body and "07.12.2026" not in body and "20.12.2026" not in body
    assert all_findings(env)[0].extra_slots == [slot(6, 23, 59).isoformat()]


async def test_empty_after_filtering_or_empty_answer_falls_back_to_the_public_slot():
    env, wid = hybrid_env(not_later_than=date(2026, 12, 6))
    env.provider.results = {"A": [offer("d1", slot(5, 9)), offer("d2", slot(5, 10))]}
    env.detail.slots = {"d1": (slot(9, 8),)}  # all after the threshold; d2 returns nothing
    result = await env.engine.run_watch(wid)
    assert result.new_findings == 2 and len(env.detail.calls) == 2
    body = bodies(env)[0]
    assert body.count("Only the earliest slot is shown (from the public directory).") == 2
    assert "05.12.2026 09:00" in body and "09.12.2026" not in body
    assert [f.extra_slots for f in all_findings(env)] == [None, None]
    assert env.watch(wid).detail_fail_count == 0  # not a failure


async def test_detail_fetches_are_capped_per_run_earliest_first():
    env, wid = hybrid_env()
    env.provider.results = {
        "A": [offer(f"d{i}", slot(10 - i, 9)) for i in range(1, 6)]  # d5 is the earliest
    }
    env.detail.slots = {f"d{i}": (slot(10 - i, 9), slot(10 - i, 15)) for i in range(1, 6)}
    await env.engine.run_watch(wid)
    assert [doctor for _, doctor in env.detail.calls] == ["d5", "d4", "d3"]
    body = bodies(env)[0]
    assert body.count("(from the Maccabi member portal)") == 3
    assert body.count("Only the earliest slot is shown") == 2  # d2 and d1 keep the public slot
    assert len(all_findings(env)) == 5


async def test_the_cap_is_configurable():
    env, wid = hybrid_env()
    env.engine._max_detail_fetches = 1
    env.provider.results = {"A": [offer("d1", slot(5)), offer("d2", slot(6))]}
    await env.engine.run_watch(wid)
    assert len(env.detail.calls) == 1


async def test_provider_error_falls_back_and_the_alert_is_delivered():
    for error in (ProviderError("portal down"), ProviderBlockedError("challenge")):
        env, wid = hybrid_env()
        env.provider.results = {"A": [offer("d1", slot(5, 9)), offer("d2", slot(6, 9))]}
        env.detail.error = error
        result = await env.engine.run_watch(wid)
        assert result.ok and result.new_findings == 2
        assert len(env.telegram.sent) == 1
        body = bodies(env)[0]
        assert "05.12.2026 09:00" in body and "could not be loaded" in body
        assert len(env.detail.calls) == 1  # no hammering after the first failure
        watch = env.watch(wid)
        assert watch.status == "ok" and watch.fail_count == 0 and watch.retry_blocked is False
        assert watch.detail_fail_count == 1
        assert type(error).__name__ in watch.detail_last_error
        assert env.profile().member_login_blocked is False
        assert all(f.delivered for f in all_findings(env))

        env.provider.results["A"].append(offer("d3", slot(4, 9)))
        await env.engine.run_watch(wid)
        assert env.watch(wid).detail_fail_count == 2  # consecutive failures are counted

        env.detail.error = None
        env.detail.slots = {"d5": (slot(3, 9), slot(3, 10))}
        env.provider.results["A"].append(offer("d5", slot(3, 9)))
        await env.engine.run_watch(wid)
        watch = env.watch(wid)
        assert watch.detail_fail_count == 0 and watch.detail_last_error is None


async def test_a_bug_in_the_detail_provider_does_not_lose_the_alert():
    env, wid = hybrid_env()
    env.provider.results = {"A": [offer("d1", slot(5, 9))]}
    env.detail.error = RuntimeError("boom")
    result = await env.engine.run_watch(wid)
    assert result.ok and len(env.telegram.sent) == 1
    assert env.watch(wid).detail_fail_count == 1 and not env.profile().member_login_blocked


async def test_auth_error_blocks_the_profile_and_sends_one_attention_message():
    env, wid = hybrid_env()
    other = env.add_watch(provider="hybrid", profile_id=1, cities=("B",))
    env.provider.results = {"A": [offer("d1", slot(5, 9)), offer("d2", slot(6, 9))]}
    env.detail.error = ProviderAuthError("login rejected")
    result = await env.engine.run_watch(wid)
    assert result.ok and result.new_findings == 2
    assert len(env.detail.calls) == 1
    first, attention = bodies(env)  # the alert first, then exactly one attention message
    assert "05.12.2026 09:00" in first and "could not be loaded" in first
    assert "Member portal login failed" in env.telegram.sent[1][1].subject
    assert "Dana" in attention and "Reset member login" in attention
    profile = env.profile()
    assert profile.member_login_blocked is True
    assert profile.member_last_error.startswith("ProviderAuthError")
    assert "member_dana" not in profile.member_last_error
    assert env.watch(wid).status == "ok" and env.watch(wid).retry_blocked is False

    # Later runs: no detail fetch, no repeated attention message, public alerts continue.
    env.provider.results["A"].append(offer("d3", slot(4, 9)))
    again = await env.engine.run_watch(wid)
    assert again.new_findings == 1 and len(env.detail.calls) == 1
    assert len(env.telegram.sent) == 3 and "could not be loaded" in bodies(env)[2]
    env.provider.results["B"] = [offer("d9", slot(3, 9), city_code="B")]
    other_run = await env.engine.run_watch(other)  # another watch of the same profile
    assert other_run.new_findings == 1 and len(env.detail.calls) == 1
    assert len(env.telegram.sent) == 4 and "Member portal" not in env.telegram.sent[3][1].subject


async def test_reset_reenables_detail_fetches():
    env, wid = hybrid_env()
    env.provider.results = {"A": [offer("d1", slot(5, 9))]}
    env.detail.error = ProviderAuthError("login rejected")
    await env.engine.run_watch(wid)
    svc = Service(
        env.sf, env.engine, {"public": env.provider}, detail_providers={"member": env.detail}
    )
    await svc.reset_member_login(1)
    profile = env.profile()
    assert profile.member_login_blocked is False and profile.member_last_error is None
    assert env.watch(wid).detail_fail_count == 0 and env.watch(wid).detail_last_error is None
    assert env.detail.resets == ["member_dana"]
    env.detail.error = None
    env.detail.slots = {"d2": (slot(4, 9), slot(4, 10))}
    env.provider.results["A"].append(offer("d2", slot(4, 9)))
    await env.engine.run_watch(wid)
    assert env.detail.calls[-1] == ("member_dana", "d2")
    assert "04.12.2026: 09:00, 10:00" in bodies(env)[-1]


async def test_remote_findings_never_trigger_a_detail_fetch():
    env, wid = hybrid_env()
    env.provider.results = {"A": [offer("d1", slot(5), visit_type=VisitType.REMOTE)]}
    result = await env.engine.run_watch(wid)
    assert result.new_findings == 1 and env.detail.calls == []
    body = bodies(env)[0]
    assert "remote" in body and "Only the earliest slot is shown" in body
    assert env.watch(wid).detail_fail_count == 0


async def test_remote_findings_do_not_use_up_the_cap_or_follow_clinic_failures():
    env, wid = hybrid_env()
    env.provider.results = {
        "A": [
            offer("r1", slot(3), visit_type=VisitType.REMOTE),
            offer("c1", slot(4)),
        ]
    }
    env.detail.slots = {"c1": (slot(4), slot(4, 12))}
    await env.engine.run_watch(wid)
    assert [d for _, d in env.detail.calls] == ["c1"]


async def test_public_watch_never_calls_the_detail_provider():
    env = Env()
    wid = env.add_watch(secret="member_dana")  # a secret is present, but the mode is public
    env.provider.results = {"A": [offer("d1", slot(5))]}
    env.detail.error = ProviderAuthError("must not be called")
    result = await env.engine.run_watch(wid)
    assert result.new_findings == 1 and env.detail.calls == []
    body = bodies(env)[0]
    assert "member portal" not in body and "Only the earliest slot" not in body
    assert env.profile().member_login_blocked is False


async def test_hybrid_without_a_provider_or_a_secret_falls_back_without_failing():
    env, wid = hybrid_env()
    env.engine._detail_providers = {}
    env.provider.results = {"A": [offer("d1", slot(5))]}
    result = await env.engine.run_watch(wid)
    assert result.ok and "could not be loaded" in bodies(env)[0]
    assert env.watch(wid).status == "ok" and env.watch(wid).detail_fail_count == 1

    env2 = Env()
    wid2 = env2.add_watch(provider="hybrid")  # no secret name
    env2.provider.results = {"A": [offer("d1", slot(5))]}
    assert (await env2.engine.run_watch(wid2)).ok
    assert env2.detail.calls == [] and env2.watch(wid2).detail_fail_count == 1


async def test_public_search_failure_in_hybrid_mode_behaves_like_public():
    env, wid = hybrid_env()
    env.provider.results = {"A": ProviderError("down")}
    result = await env.engine.run_watch(wid)
    assert not result.ok and env.watch(wid).status == "failing"
    assert env.detail.calls == []


async def test_secret_name_and_targets_never_reach_logs(caplog):
    caplog.set_level("DEBUG")
    env, wid = hybrid_env()
    env.provider.results = {"A": [offer("d1", slot(5))]}
    env.detail.error = ProviderAuthError("login rejected for member_dana")
    await env.engine.run_watch(wid)
    assert "member_dana" not in caplog.text and "secret-telegram-target" not in caplog.text
