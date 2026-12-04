import json
import re
from datetime import datetime, timedelta
from importlib import resources

import pytest
from core_helpers import Env, offer

from tor_finder.contracts import ProviderError
from tor_finder.core.decision import NewFinding
from tor_finder.core.messages import (
    render_failing,
    render_findings,
    render_recovered,
    render_test_notification,
)
from tor_finder.i18n import LANGUAGES

LANGS = sorted(LANGUAGES)
PLACEHOLDER = re.compile(r"\{[^}]*\}")


def catalog(lang):
    path = resources.files("tor_finder").joinpath("locales", "notify", f"{lang}.json")
    return json.loads(path.read_text(encoding="utf-8"))


def test_catalogues_have_the_same_keys():
    reference = set(catalog("en"))
    for lang in LANGS:
        assert set(catalog(lang)) == reference, lang


@pytest.mark.parametrize("lang", LANGS)
def test_catalogue_placeholders_match_english(lang):
    english = catalog("en")
    for key, text in catalog(lang).items():
        assert set(PLACEHOLDER.findall(text)) == set(PLACEHOLDER.findall(english[key])), key


def sample_findings():
    slot = datetime(2026, 12, 5, 14, 30)
    return [
        NewFinding(offer("d1", slot, name="Dr. Levi"), slot),
        NewFinding(offer("d2", slot, visit_type=offer().visit_type.REMOTE, url=None), slot),
    ]


@pytest.mark.parametrize("lang", LANGS)
def test_every_message_kind_renders_without_leftovers(lang):
    notes = [
        render_findings("Dana: Eyes", sample_findings(), lang),
        render_failing("Dana: Eyes", "ProviderError: down", lang),
        render_recovered("Dana: Eyes", lang),
        render_test_notification(lang),
    ]
    for note in notes:
        assert note.subject and note.body
        assert "\n" not in note.subject
        for text in (note.subject, note.body):
            assert not PLACEHOLDER.search(text)
    findings = notes[0]
    assert "05.12.2026 14:30" in findings.body and "Dr. Levi" in findings.body
    assert "https://example.test/book" in findings.body.splitlines()  # URL on its own line
    assert catalog(lang)["visit_clinic"] in findings.body
    assert catalog(lang)["visit_remote"] in findings.body
    assert "ProviderError: down" in notes[1].body


def test_languages_differ():
    texts = {render_recovered("X", lang).subject for lang in LANGS}
    assert len(texts) == len(LANGS)


async def test_channels_with_different_languages_get_their_own_language():
    env = Env()
    wid = env.add_watch(channels=("telegram", "email"), languages={"telegram": "he", "email": "ru"})
    env.provider.results = {"A": [offer("d1")]}
    await env.engine.run_watch(wid)
    assert env.telegram.sent[0][1] == render_findings("Dana: עיניים", _one(env), "he")
    assert env.email.sent[0][1].subject == catalog("ru")["findings_subject"].format(
        count=1, label="Dana: עיניים"
    )


def _one(env):
    return [NewFinding(offer("d1"), offer("d1").slots[0])]


async def test_failure_and_recovery_messages_are_localised_per_channel():
    env = Env()
    wid = env.add_watch(channels=("telegram", "email"), languages={"telegram": "he"})
    env.provider.results = {"A": ProviderError("down")}
    await env.engine.run_watch(wid)
    env.provider.results = {"A": []}
    await env.engine.run_watch(wid)
    assert env.telegram.sent[0][1].subject.startswith(
        catalog("he")["failing_subject"].split("{")[0]
    )
    assert env.email.sent[0][1].subject.startswith("Monitoring is not working")
    assert env.telegram.sent[1][1].subject.startswith(
        catalog("he")["recovered_subject"].split("{")[0]
    )
    assert env.email.sent[1][1].subject.startswith("Monitoring recovered")


async def test_render_once_per_language(monkeypatch):
    env = Env()
    wid = env.add_watch(channels=("telegram", "email"))  # both English
    env.provider.results = {"A": [offer("d1")]}
    calls = []
    import tor_finder.core.engine as engine_module

    original = engine_module.render_findings
    monkeypatch.setattr(
        engine_module, "render_findings", lambda *a: calls.append(a[2]) or original(*a)
    )
    await env.engine.run_watch(wid)
    assert calls == ["en"]


def hybrid_finding(slots, detail="member"):
    from tor_finder.core.decision import NewFinding

    first = min(slots) if slots else datetime(2026, 12, 5, 9, 0)
    return NewFinding(
        offer=offer("d1", first), slot=first, detail=detail, member_slots=tuple(slots)
    )


@pytest.mark.parametrize("lang", LANGS)
def test_member_slots_are_grouped_by_day_in_every_language(lang):
    slots = [
        datetime(2026, 12, 5, 9, 0),
        datetime(2026, 12, 5, 10, 30),
        datetime(2026, 12, 6, 8, 0),
    ]
    body = render_findings("Dana: עיניים", [hybrid_finding(slots)], lang).body
    assert "05.12.2026: 09:00, 10:30" in body and "06.12.2026: 08:00" in body
    assert "‎05.12.2026" in body  # each day line is pinned left to right
    assert "slots_member" not in body and "slots_more" not in body


@pytest.mark.parametrize("lang", LANGS)
def test_single_unavailable_and_more_notes_are_translated(lang):
    many = [datetime(2026, 12, 5, 8, 0) + timedelta(hours=i) for i in range(13)]
    assert "18:00" not in render_findings("x", [hybrid_finding(many)], lang).body
    more = catalog(lang)["slots_more"].format(count=3)
    assert more in render_findings("x", [hybrid_finding(many)], lang).body
    single = render_findings("x", [hybrid_finding([], "single")], lang).body
    assert catalog(lang)["slots_single"] in single and "05.12.2026 09:00" in single
    down = render_findings("x", [hybrid_finding([], "unavailable")], lang).body
    assert catalog(lang)["slots_unavailable"] in down
    assert catalog(lang)["slots_single"] not in down


def test_public_findings_message_is_unchanged_without_a_detail_marker():
    body = render_findings("x", [hybrid_finding([], None)], "en").body
    assert "Only the earliest slot" not in body and "could not be loaded" not in body


def test_member_login_failed_message_names_the_profile_and_no_secret():
    from tor_finder.core.messages import render_member_login_failed

    for lang in LANGS:
        note = render_member_login_failed("Dana", lang)
        assert "Dana" in note.subject and "Dana" in note.body
        assert "{" not in note.body and "{" not in note.subject
