from datetime import date

import pytest
from core_helpers import Env, offer

from tor_finder.contracts import City, DoctorInfo, ProviderError
from tor_finder.core.service import (
    MAX_DOCTORS,
    NotFoundError,
    Service,
    ValidationError,
    WatchData,
    WatchDoctor,
)


def make():
    env = Env()
    svc = Service(
        env.sf, env.engine, {"public": env.provider}, clock=env.clock, secrets_dir=env.secrets_dir
    )
    env.secret("maccabi_dana")
    env.secret("member_dana")
    return env, svc


def data(profile_id, **kw):
    base = {
        "profile_id": profile_id,
        "specialty_code": "S",
        "specialty_name": "עיניים",
        "cities": [City("A", "עיר A"), City("B", "עיר B")],
    }
    base.update(kw)
    return WatchData(**base)


def test_profile_and_destination_crud():
    _, svc = make()
    p = svc.create_profile("  Dana ", credentials_secret="maccabi_dana")
    assert p.name == "Dana" and svc.get_profile(p.id).credentials_secret == "maccabi_dana"
    svc.update_profile(p.id, "Dina")
    assert svc.list_profiles()[0].name == "Dina"
    c = svc.create_channel(p.id, "telegram", " 123 ")
    assert (c.profile_id, c.kind, c.target, c.enabled, c.language) == (
        p.id,
        "telegram",
        "123",
        True,
        "en",
    )
    assert svc.set_channel_enabled(c.id, False).enabled is False
    assert svc.get_channel(c.id).enabled is False and svc.list_channels(p.id)[0].id == c.id
    svc.delete_channel(c.id)
    assert svc.list_channels() == []
    svc.delete_profile(p.id)
    with pytest.raises(NotFoundError):
        svc.get_profile(p.id)


def test_deleting_a_profile_removes_its_destinations_only():
    _, svc = make()
    a, b = svc.create_profile("A"), svc.create_profile("B")
    svc.create_channel(a.id, "telegram", "1")
    svc.create_channel(a.id, "email", "a@b.test")
    keep = svc.create_channel(b.id, "telegram", "1")
    svc.delete_profile(a.id)
    assert [c.id for c in svc.list_channels()] == [keep.id]


@pytest.mark.parametrize(
    ("kind", "target"),
    [("sms", "1"), ("telegram", "  "), ("telegram", "abc"), ("telegram", "12.5"), ("telegram", "--5"),
     ("telegram", "١٢٣"), ("telegram", "1" * 21), ("email", "plain"), ("email", "a@b"),
     ("email", "a@@b.test"), ("email", "a b@c.test"), ("email", "a@b..test"), ("email", "@b.test"),
     ("email", "a@.test"), ("email", "a@b.test."), ("email", "a@b\x00.test"),
     ("email", "a@" + "b" * 250 + ".test"), ("email", "a\n@b.test"), ("email", "")],
)  # fmt: skip
def test_destination_targets_are_validated(kind, target):
    _, svc = make()
    p = svc.create_profile("Dana")
    with pytest.raises(ValidationError) as info:
        svc.create_channel(p.id, kind, target)
    assert target.strip() == "" or target not in str(info.value)
    assert svc.list_channels() == []


@pytest.mark.parametrize(
    ("kind", "target"),
    [("telegram", "123456789"), ("telegram", "-1001234567890"), ("telegram", "0"),
     ("email", "dana@example.org"), ("email", "d.a+na@mail.example.co.il"), ("email", "a@b.cd")],
)  # fmt: skip
def test_valid_destination_targets(kind, target):
    _, svc = make()
    p = svc.create_profile("Dana")
    assert svc.create_channel(p.id, kind, target).target == target


def test_destination_duplicates_per_profile_are_refused_but_not_across_profiles():
    _, svc = make()
    a, b = svc.create_profile("A"), svc.create_profile("B")
    svc.create_channel(a.id, "email", "Dana@Example.org")
    with pytest.raises(ValidationError, match="already exists"):
        svc.create_channel(a.id, "email", "dana@example.org")
    svc.create_channel(b.id, "email", "dana@example.org")
    with pytest.raises(NotFoundError):
        svc.create_channel(99, "telegram", "1")


def test_enabled_destination_counts():
    _, svc = make()
    a, b, c = (svc.create_profile(n) for n in "ABC")
    svc.create_channel(a.id, "telegram", "1")
    off = svc.create_channel(a.id, "email", "a@b.test")
    svc.set_channel_enabled(off.id, False)
    svc.create_channel(b.id, "telegram", "2")
    svc.create_channel(b.id, "email", "b@b.test")
    assert svc.enabled_destination_counts() == {a.id: 1, b.id: 2, c.id: 0}


def test_profile_validation_blank_name():
    _, svc = make()
    with pytest.raises(ValidationError):
        svc.create_profile(" ")


def test_watch_create_defaults_and_order():
    _, svc = make()
    p = svc.create_profile("Dana")
    c = svc.create_channel(p.id, "telegram", "1")
    w = svc.create_watch(data(p.id))
    assert w.interval_minutes == 10 and w.visit_type == "any" and w.provider == "public"
    assert [x["code"] for x in w.cities] == ["A", "B"]
    assert [ch.id for ch in w.profile.channels] == [c.id] and w.profile.name == "Dana"
    assert w.next_check_at is None and w.status == "ok"


@pytest.mark.parametrize(
    "kw",
    [
        {"interval_minutes": 0},
        {"cities": []},
        {"visit_type": "home"},
        {"provider": "member"},
        {"specialty_code": " "},
        {"cities": [City("A", "x"), City("A", "y")]},
    ],
)
def test_watch_validation(kw):
    _, svc = make()
    p = svc.create_profile("Dana")
    with pytest.raises((ValidationError, NotFoundError)):
        svc.create_watch(data(p.id, **kw))
    assert svc.list_watches() == []


def test_watch_unknown_profile_and_update_and_delete():
    _, svc = make()
    with pytest.raises(NotFoundError):
        svc.create_watch(data(42))
    p = svc.create_profile("Dana")
    w = svc.create_watch(data(p.id))
    w = svc.update_watch(
        w.id, data(p.id, interval_minutes=5, not_later_than=date(2026, 12, 31), visit_type="remote")
    )
    assert (w.interval_minutes, w.visit_type, w.not_later_than) == (5, "remote", date(2026, 12, 31))
    with pytest.raises(ValidationError):
        svc.update_watch(w.id, data(p.id, interval_minutes=0))
    assert svc.get_watch(w.id).interval_minutes == 5
    assert svc.set_watch_enabled(w.id, False).enabled is False
    svc.delete_watch(w.id)
    assert svc.list_watches() == []


async def test_run_watch_now_findings_and_reset():
    env, svc = make()
    p = svc.create_profile("Dana")
    w = svc.create_watch(data(p.id))
    env.provider.results = {"A": [offer("d1")]}
    result = await svc.run_watch_now(w.id)
    assert result.new_findings == 1
    assert len(svc.list_findings()) == 1
    assert len(svc.list_findings(watch_id=w.id, limit=1)) == 1
    assert svc.list_findings(watch_id=w.id + 1) == []
    with pytest.raises(NotFoundError):
        await svc.run_watch_now(999)

    from tor_finder.contracts import ProviderAuthError

    env.provider.results = {"A": ProviderAuthError("no")}
    await svc.run_watch_now(w.id)
    assert svc.get_watch(w.id).retry_blocked
    reset = svc.reset_watch(w.id)
    assert (reset.status, reset.fail_count, reset.retry_blocked, reset.last_error) == (
        "ok",
        0,
        False,
        None,
    )


async def test_catalogue_cached_for_a_day():
    from datetime import timedelta

    env, svc = make()
    assert [c.code for c in await svc.get_cities()] == ["A"]
    await svc.get_cities()
    assert [s.name for s in await svc.get_specialties()] == ["עיניים"]
    await svc.get_specialties()
    assert (env.provider.cities_calls, env.provider.specialties_calls) == (1, 1)
    env.clock.now += timedelta(hours=23)
    await svc.get_cities()
    assert env.provider.cities_calls == 1
    env.clock.now += timedelta(hours=2)
    await svc.get_cities()
    assert env.provider.cities_calls == 2


def test_destination_language_default_and_validation():
    _, svc = make()
    p = svc.create_profile("Dana")
    assert svc.create_channel(p.id, "telegram", "1").language == "en"
    assert svc.create_channel(p.id, "email", "a@b.test", language="he").language == "he"
    with pytest.raises(ValidationError):
        svc.create_channel(p.id, "telegram", "2", language="xx")


def make_hybrid(with_detail=True):
    env = Env()
    detail = {"member": env.detail} if with_detail else None
    svc = Service(
        env.sf,
        env.engine,
        {"public": env.provider},
        clock=env.clock,
        detail_providers=detail,
        secrets_dir=env.secrets_dir,
    )
    env.secret("maccabi_dana")
    env.secret("member_dana")
    return env, svc


def test_hybrid_watch_needs_a_secret_name_and_a_provider_with_distinct_messages():
    _, svc = make_hybrid()
    bare = svc.create_profile("Bare")
    with pytest.raises(ValidationError, match="hybrid mode requires a member login"):
        svc.create_watch(data(bare.id, provider="hybrid"))
    ok = svc.create_profile("Dana", credentials_secret="maccabi_dana")
    watch = svc.create_watch(data(ok.id, provider="hybrid"))
    assert watch.provider == "hybrid"
    with pytest.raises(ValidationError, match="hybrid mode requires"):
        svc.update_watch(watch.id, data(bare.id, provider="hybrid"))
    assert svc.update_watch(watch.id, data(bare.id, provider="public")).provider == "public"

    _, plain = make_hybrid(with_detail=False)
    assert plain.detail_available() is False and svc.detail_available() is True
    profile = plain.create_profile("Dana", credentials_secret="maccabi_dana")
    with pytest.raises(ValidationError, match="hybrid mode is not available"):
        plain.create_watch(data(profile.id, provider="hybrid"))
    assert plain.create_watch(data(profile.id, provider="public")).provider == "public"
    with pytest.raises(ValidationError, match="unknown provider"):
        plain.create_watch(data(profile.id, provider="member"))


@pytest.mark.parametrize(
    "name",
    ["../etc/passwd", "..", ".", "a/b", "a\\b", ".hidden", "with space", "a;b", "x" * 101,
     "/run/secrets/x", "דנה", "a\nb", "a\x00b"],
)  # fmt: skip
def test_secret_name_rejects_paths_and_odd_characters(name):
    _, svc = make_hybrid()
    with pytest.raises(ValidationError, match="secret name"):
        svc.create_profile("Dana", credentials_secret=name)
    profile = svc.create_profile("Dana")
    with pytest.raises(ValidationError, match="secret name"):
        svc.update_profile(profile.id, "Dana", credentials_secret=name)
    assert svc.get_profile(profile.id).credentials_secret is None


@pytest.mark.parametrize("name", ["member_dana", "Dana-1", "m.dana", "a" * 100, "7"])
def test_secret_name_accepts_plain_names(name):
    env, svc = make_hybrid()
    env.secret(name)
    assert svc.create_profile("Dana", credentials_secret=f" {name} ").credentials_secret == name


def test_blank_secret_name_clears_it():
    _, svc = make_hybrid()
    profile = svc.create_profile("Dana", credentials_secret="member_dana")
    assert (
        svc.update_profile(profile.id, "Dana", credentials_secret="  ").credentials_secret is None
    )


async def test_reset_member_login_without_reset_method_or_secret():
    env, svc = make_hybrid()
    profile = svc.create_profile("Dana", credentials_secret="member_dana")
    with env.sf() as s:
        s.get(type(profile), profile.id).member_login_blocked = True
        s.commit()
    env.detail.reset = None  # a provider without a usable reset()
    assert (await svc.reset_member_login(profile.id)).member_login_blocked is False
    with pytest.raises(NotFoundError):
        await svc.reset_member_login(999)


async def test_reset_member_login_awaits_an_async_reset():
    env, svc = make_hybrid()
    profile = svc.create_profile("Dana", credentials_secret="member_dana")
    seen = []

    async def reset(ref):
        seen.append(ref)

    env.detail.reset = reset
    await svc.reset_member_login(profile.id)
    assert seen == ["member_dana"]


def test_secret_name_requires_an_existing_regular_file_and_never_reads_it(tmp_path):
    env, svc = make_hybrid()
    typed = "Sup3rS3cret9"
    with pytest.raises(ValidationError, match="no credentials file") as info:
        svc.create_profile("Dana", credentials_secret=typed)
    assert typed not in str(info.value)
    (env.secrets_dir / "adir").mkdir()
    with pytest.raises(ValidationError, match="no credentials file"):
        svc.create_profile("Dana", credentials_secret="adir")  # a directory is not a file
    unreadable = env.secrets_dir / "locked"
    unreadable.write_text("x")
    unreadable.chmod(0o000)  # existence is enough: the file is never opened
    try:
        assert (
            svc.create_profile("Dana", credentials_secret="locked").credentials_secret == "locked"
        )
    finally:
        unreadable.chmod(0o600)


def test_secrets_dir_defaults_to_the_environment_like_the_member_provider(monkeypatch, tmp_path):
    env = Env()
    svc = Service(env.sf, env.engine, {"public": env.provider})
    monkeypatch.delenv("TOR_FINDER_SECRETS_DIR", raising=False)
    assert str(svc.secrets_dir()) == "/run/secrets"
    monkeypatch.setenv("TOR_FINDER_SECRETS_DIR", str(tmp_path))
    assert svc.secrets_dir() == tmp_path
    (tmp_path / "member_x").write_text("x")
    assert svc.credentials_file_exists("member_x")
    assert not svc.credentials_file_exists("../member_x") and not svc.credentials_file_exists(None)


# ---- doctors of a watch ----------------------------------------------------------------------


def test_watch_without_doctors_means_all_doctors():
    _, svc = make()
    p = svc.create_profile("Dana")
    assert svc.create_watch(data(p.id)).doctors == []


def test_doctors_are_stored_cleaned_deduplicated_and_replaced_on_update():
    _, svc = make()
    p = svc.create_profile("Dana")
    doctors = [
        WatchDoctor(" 123 ", "  ד״ר כהן "),
        WatchDoctor("456", "ד״ר לוי"),
        WatchDoctor("123", "another spelling"),  # duplicate id: the first is kept
    ]
    w = svc.create_watch(data(p.id, doctors=doctors))
    assert w.doctors == [{"id": "123", "name": "ד״ר כהן"}, {"id": "456", "name": "ד״ר לוי"}]
    w = svc.update_watch(w.id, data(p.id, doctors=[WatchDoctor("789", "x")]))
    assert w.doctors == [{"id": "789", "name": "x"}]
    assert svc.update_watch(w.id, data(p.id)).doctors == []


@pytest.mark.parametrize(
    "doctors",
    [
        [WatchDoctor(str(i), f"d{i}") for i in range(MAX_DOCTORS + 1)],
        [WatchDoctor("12a", "x")],
        [WatchDoctor("", "x")],
        [WatchDoctor("1" * 21, "x")],
        [WatchDoctor("-5", "x")],
        [WatchDoctor("1", "   ")],
        [WatchDoctor("1", "n" * 201)],
    ],
)
def test_invalid_doctors_are_refused_with_a_validation_error(doctors):
    _, svc = make()
    p = svc.create_profile("Dana")
    with pytest.raises(ValidationError):
        svc.create_watch(data(p.id, doctors=doctors))
    assert svc.list_watches() == []


def test_doctor_limits_are_inclusive_and_duplicates_do_not_count():
    _, svc = make()
    p = svc.create_profile("Dana")
    full = [WatchDoctor(str(i), f"d{i}") for i in range(MAX_DOCTORS)]
    boundary = [WatchDoctor("1" * 20, "n" * 200)]
    assert len(svc.create_watch(data(p.id, doctors=full + full)).doctors) == MAX_DOCTORS
    assert svc.create_watch(data(p.id, doctors=boundary)).doctors[0]["id"] == "1" * 20


async def test_list_doctors_is_cached_for_ten_minutes_per_specialty_and_city():
    from datetime import timedelta

    env, svc = make()
    env.provider.doctors = {"A": [DoctorInfo("1", "ד״ר א", "עיר A", "הרצל 1")]}
    assert [d.employee_id for d in await svc.list_doctors("S", "A")] == ["1"]
    await svc.list_doctors("S", "A")
    assert env.provider.doctor_calls == [("S", "A")]
    await svc.list_doctors("S", "B")  # another city is another entry
    await svc.list_doctors("T", "A")  # and so is another specialty
    assert env.provider.doctor_calls == [("S", "A"), ("S", "B"), ("T", "A")]
    env.clock.now += timedelta(minutes=9)
    await svc.list_doctors("S", "A")
    assert len(env.provider.doctor_calls) == 3
    env.clock.now += timedelta(minutes=2)
    await svc.list_doctors("S", "A")
    assert env.provider.doctor_calls[-1] == ("S", "A") and len(env.provider.doctor_calls) == 4


async def test_list_doctors_failures_are_not_cached():
    env, svc = make()
    calls = []

    async def boom(specialty_code, city_code):
        calls.append(city_code)
        raise ProviderError("down")

    env.provider.list_doctors = boom
    for _ in range(2):
        with pytest.raises(ProviderError):
            await svc.list_doctors("S", "A")
    assert calls == ["A", "A"]
