"""One-time Telegram linking, with a fake Telegram."""

import asyncio
import hashlib
from datetime import datetime, timedelta

import pytest
from core_helpers import Clock, Env
from sqlalchemy import select, text

from tor_finder.contracts import NotifierError
from tor_finder.core.models import Channel, Profile, TelegramLink
from tor_finder.core.telegram_link import LINK_TTL, TelegramLinker
from tor_finder.notifiers.telegram import TelegramConflictError

T0 = datetime(2026, 11, 22, 12, 0)


class FakeTelegram:
    def __init__(self):
        self.username = "torbot"
        self.me_calls = 0
        self.me_error = None
        self.batches = []  # each get_updates call returns the next batch
        self.update_error = None
        self.offsets = []
        self.sent = []
        self.send_error = None

    async def get_me(self):
        self.me_calls += 1
        if self.me_error:
            raise self.me_error
        return {"username": self.username}

    async def get_updates(self, offset, timeout):
        self.offsets.append((offset, timeout))
        if self.update_error:
            raise self.update_error
        return self.batches.pop(0) if self.batches else []

    async def send(self, target, notification):
        if self.send_error:
            raise self.send_error
        self.sent.append((target, notification))


def message(update_id, text_, chat_id=4242):
    return {"update_id": update_id, "message": {"text": text_, "chat": {"id": chat_id}}}


def make(**kw):
    env = Env()
    env.clock = Clock(T0)
    tg = FakeTelegram()
    linker = TelegramLinker(env.sf, tg, env.clock, retry_seconds=0.0, idle_seconds=0.01, **kw)
    with env.sf() as s:
        s.add_all([Profile(name="Dana"), Profile(name="Eli")])
        s.commit()
    return env, tg, linker


def channels(env):
    with env.sf() as s:
        return [
            (c.profile_id, c.kind, c.target, c.enabled, c.language)
            for c in s.scalars(select(Channel))
        ]


async def test_valid_code_links_the_chat_and_confirms_in_the_link_language(caplog):
    caplog.set_level("DEBUG")
    env, tg, linker = make()
    offer = await linker.create(1, "he")
    assert offer.url == f"https://t.me/torbot?start={offer.code}" and len(offer.code) >= 32
    assert offer.expires_at == T0 + LINK_TTL and linker.pending_count() == 1
    tg.batches = [[message(10, f"/start {offer.code}")]]
    assert await linker.poll_once() == 1
    assert channels(env) == [(1, "telegram", "4242", True, "he")]
    ((target, note),) = tg.sent
    assert target == "4242" and "Dana" in note.body and "חובר" in note.subject
    assert linker.pending_count() == 0 and linker.offer_for(1) is None
    assert linker.recently_linked(1) and linker.status(1) == {
        "pending": False, "linked": True, "conflict": False}  # fmt: skip
    assert (
        offer.code not in caplog.text and "4242" not in caplog.text and "/start" not in caplog.text
    )
    assert "telegram linked for profile 1" in caplog.text


async def test_the_code_is_stored_hashed_and_get_me_is_called_once():
    env, tg, linker = make()
    first = await linker.create(1, "en")
    second = await linker.create(2, "en")
    assert tg.me_calls == 1
    with env.sf() as s:
        rows = {r.profile_id: r for r in s.scalars(select(TelegramLink))}
        assert rows[1].code_hash == hashlib.sha256(first.code.encode()).hexdigest()
        assert rows[1].created_at == T0 and rows[2].code_hash != rows[1].code_hash
    with env.sf() as s:
        dump = " ".join(
            str(v) for row in s.execute(text("SELECT * FROM telegram_links")) for v in row
        )
    assert first.code not in dump and second.code not in dump


async def test_codes_have_enough_entropy_and_differ():
    _, _, linker = make()
    codes = {(await linker.create(1, "en")).code for _ in range(20)}
    assert len(codes) == 20 and all(len(c) >= 22 for c in codes)  # >= 128 bits in base64url


async def test_wrong_garbage_and_foreign_messages_are_ignored_without_a_reply():
    env, tg, linker = make()
    offer = await linker.create(1, "en")
    tg.batches = [[
        message(1, "/start nonsense"), message(2, "hello"), message(3, "/start"),
        message(4, f"{offer.code}"), message(5, f"/start {offer.code} extra"),
        {"update_id": 6}, {"update_id": 7, "message": {"chat": {"id": 1}}},
        {"update_id": 8, "message": {"text": f"/start {offer.code}", "chat": {"id": True}}},
    ]]  # fmt: skip
    assert await linker.poll_once() == 0
    assert channels(env) == [] and tg.sent == [] and linker.pending_count() == 1


async def test_a_code_works_once():
    env, tg, linker = make()
    offer = await linker.create(1, "en")
    tg.batches = [[message(1, f"/start {offer.code}")], [message(2, f"/start {offer.code}", 999)]]
    assert await linker.poll_once() == 1
    assert await linker.poll_once() == 0  # reused, from another chat
    assert channels(env) == [(1, "telegram", "4242", True, "en")] and len(tg.sent) == 1


async def test_an_expired_code_is_ignored_without_a_reply():
    env, tg, linker = make()
    offer = await linker.create(1, "en")
    env.clock.now = T0 + LINK_TTL + timedelta(seconds=1)
    assert linker.pending_count() == 0 and linker.offer_for(1) is None
    tg.batches = [[message(1, f"/start {offer.code}")]]
    assert await linker.poll_once() == 0
    assert channels(env) == [] and tg.sent == []
    with env.sf() as s:
        assert s.scalars(select(TelegramLink)).first() is None  # purged


async def test_a_code_just_inside_the_window_still_works():
    env, tg, linker = make()
    offer = await linker.create(1, "en")
    env.clock.now = T0 + LINK_TTL - timedelta(seconds=1)
    tg.batches = [[message(1, f"/start {offer.code}")]]
    assert await linker.poll_once() == 1


async def test_two_profiles_pending_at_once_are_linked_independently():
    env, tg, linker = make()
    dana = await linker.create(1, "en")
    eli = await linker.create(2, "ru")
    assert linker.pending_count() == 2
    tg.batches = [
        [message(1, f"/start@torbot {eli.code}", 222), message(2, f"/start {dana.code}", 111)]
    ]
    assert await linker.poll_once() == 2
    assert sorted(channels(env)) == [
        (1, "telegram", "111", True, "en"),
        (2, "telegram", "222", True, "ru"),
    ]
    assert {t for t, _ in tg.sent} == {"111", "222"}


async def test_a_new_code_for_a_profile_replaces_its_previous_one():
    _, tg, linker = make()
    old = await linker.create(1, "en")
    new = await linker.create(1, "en")
    assert linker.pending_count() == 1
    tg.batches = [[message(1, f"/start {old.code}")]]
    assert await linker.poll_once() == 0
    tg.batches = [[message(2, f"/start {new.code}")]]
    assert await linker.poll_once() == 1


async def test_an_existing_disabled_destination_is_enabled_not_duplicated():
    env, tg, linker = make()
    with env.sf() as s:
        s.add(
            Channel(
                profile_id=1, name="t", kind="telegram", target="4242", enabled=False, language="he"
            )
        )
        s.commit()
    offer = await linker.create(1, "ru")
    tg.batches = [[message(1, f"/start {offer.code}")]]
    await linker.poll_once()
    assert channels(env) == [(1, "telegram", "4242", True, "he")]  # kept its language


async def test_updates_are_acknowledged_with_the_offset():
    _, tg, linker = make()
    await linker.create(1, "en")
    tg.batches = [[message(41, "x"), message(43, "y")], []]
    await linker.poll_once()
    await linker.poll_once()
    assert tg.offsets == [(None, 25), (44, 25)]


async def test_a_failing_confirmation_does_not_undo_the_link(caplog):
    caplog.set_level("DEBUG")
    env, tg, linker = make()
    tg.send_error = NotifierError("down")
    offer = await linker.create(1, "en")
    tg.batches = [[message(1, f"/start {offer.code}")]]
    assert await linker.poll_once() == 1 and len(channels(env)) == 1
    assert "confirmation failed (NotifierError)" in caplog.text and offer.code not in caplog.text


async def test_get_me_failure_creates_nothing():
    env, tg, linker = make()
    tg.me_error = NotifierError("Telegram request failed: ConnectError")
    with pytest.raises(NotifierError):
        await linker.create(1, "en")
    with pytest.raises(LookupError):
        await linker.create(99, "en")
    with env.sf() as s:
        assert s.scalars(select(TelegramLink)).first() is None


async def run_for(linker, seconds=0.2):
    stop = asyncio.Event()
    task = asyncio.create_task(linker.run(stop))
    await asyncio.sleep(seconds)
    stop.set()
    linker._wake.set()
    await asyncio.wait_for(task, 2)


async def test_polling_runs_only_while_a_code_is_pending():
    env, tg, linker = make()
    await run_for(linker, 0.05)
    assert tg.offsets == []  # nothing pending: no getUpdates at all
    offer = await linker.create(1, "en")
    tg.batches = [[message(1, f"/start {offer.code}")]]
    await run_for(linker, 0.1)
    assert len(tg.offsets) == 1 and channels(env)  # linked; the next iteration stops polling
    count = len(tg.offsets)
    await run_for(linker, 0.05)
    assert len(tg.offsets) == count


async def test_webhook_conflict_stops_polling_and_a_new_link_retries(caplog):
    caplog.set_level("DEBUG")
    _, tg, linker = make()
    offer = await linker.create(1, "en")
    tg.update_error = TelegramConflictError("Telegram refused getUpdates (HTTP 409)")
    await run_for(linker, 0.1)
    assert linker.conflict is True and len(tg.offsets) == 1  # not retried forever
    assert linker.status(1)["conflict"] is True
    assert offer.code not in caplog.text
    tg.update_error = None
    await linker.create(1, "en")  # the owner fixed the webhook and asked again
    assert linker.conflict is False


async def test_transient_errors_are_retried_with_a_pause(caplog):
    caplog.set_level("DEBUG")
    _, tg, linker = make()
    await linker.create(1, "en")
    tg.update_error = NotifierError("Telegram request failed: ReadTimeout")
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        await asyncio.sleep(0.01)

    linker._sleep = fake_sleep
    await run_for(linker, 0.1)
    assert len(tg.offsets) >= 2 and sleeps
    assert "polling failed (NotifierError)" in caplog.text and "ReadTimeout" not in caplog.text
