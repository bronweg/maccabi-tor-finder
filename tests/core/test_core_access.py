"""Ownership, sharing and the access layer (``core.access``), below the web routes."""

import asyncio

import pytest
from core_helpers import Env, offer
from sqlalchemy import inspect, select, text

from tor_finder.contracts import City
from tor_finder.core.access import (
    ANONYMOUS_ADMIN,
    Access,
    ForbiddenError,
    Principal,
    normalize_username,
)
from tor_finder.core.db import make_engine, migrate, open_database
from tor_finder.core.models import Finding, Profile, ProfileShare
from tor_finder.core.service import NotFoundError, Service, ValidationError, WatchData

ALICE = Principal("alice", is_admin=False)
VERA = Principal("vera", is_admin=False)
BOB = Principal("bob", is_admin=False)
ROOT = Principal("root", is_admin=True, groups=("admins",))


def make():
    env = Env()
    svc = Service(
        env.sf, env.engine, {"public": env.provider}, clock=env.clock, secrets_dir=env.secrets_dir
    )
    return env, svc


def watch_data(profile_id):
    return WatchData(profile_id, "S", "eyes", [City("A", "A")])


def world():
    env, svc = make()
    one = svc.create_profile("One", owner="Alice")  # stored lower-cased
    two = svc.create_profile("Two", owner="alice")
    three = svc.create_profile("Three", owner="bob")
    four = svc.create_profile("Four")
    for profile in (one, two, three, four):
        svc.create_watch(watch_data(profile.id))
    svc.add_share(one.id, "VERA")
    return env, svc


@pytest.mark.parametrize(
    "value,expected",
    [
        ("Alice", "alice"),
        (" bob ", "bob"),
        ("a.b_c-d@E.com", "a.b_c-d@e.com"),
        ("x" * 64, "x" * 64),
        ("x" * 65, None),
        ("", None),
        (None, None),
        ("a b", None),
        ("a/b", None),
        ("a,b", None),
        ("ünï", None),
        ("a\nb", None),
        ("a\n", "a"),  # surrounding whitespace is stripped, never matched across lines
    ],
)
def test_user_names(value, expected):
    assert normalize_username(value) == expected


def test_owner_is_stored_lower_cased_and_validated():
    _, svc = make()
    assert svc.create_profile("A", owner="MiXed").owner == "mixed"
    with pytest.raises(ValidationError):
        svc.create_profile("B", owner="bad name")
    profile = svc.create_profile("C")
    assert profile.owner is None
    assert svc.set_profile_owner(profile.id, " Carol ").owner == "carol"
    assert svc.set_profile_owner(profile.id, "  ").owner is None
    with pytest.raises(ValidationError):
        svc.set_profile_owner(profile.id, "no/slash")


def test_roles():
    _, svc = world()

    def roles(who):
        return Access(svc, who).roles()

    assert roles(ALICE) == {1: "manage", 2: "manage"}
    assert roles(VERA) == {1: "view"}
    assert roles(BOB) == {3: "manage"}
    assert roles(ROOT) == dict.fromkeys((1, 2, 3, 4), "manage")
    assert roles(ANONYMOUS_ADMIN) == dict.fromkeys((1, 2, 3, 4), "manage")
    assert Access(svc, Principal("nobody", False)).roles() == {}


def test_an_ownerless_profile_is_for_administrators_only():
    _, svc = world()
    assert 4 not in Access(svc, ALICE).roles() and 4 in Access(svc, ROOT).roles()
    svc.add_share(4, "vera")  # a share can still be granted by an administrator
    assert Access(svc, VERA).roles()[4] == "view"


def test_profile_checks_raise_not_found_not_forbidden():
    _, svc = world()
    for who, pid in ((BOB, 1), (VERA, 2), (BOB, 99)):
        with pytest.raises(NotFoundError):
            Access(svc, who).profile(pid)
    with pytest.raises(NotFoundError):  # view access is not enough to manage
        Access(svc, VERA).profile(1)
    assert Access(svc, VERA).profile(1, manage=False).id == 1


def test_a_viewer_cannot_use_any_mutating_call():
    _, svc = world()
    access = Access(svc, VERA)
    calls = [
        lambda: access.rename_profile(1, "x"),
        lambda: access.delete_profile(1),
        lambda: access.add_share(1, "zed"),
        lambda: access.remove_share(1, "vera"),
        lambda: access.shares(1),
        lambda: access.create_channel(1, "email", "a@b.test", language="en"),
        lambda: access.channel(1, 1),
        lambda: access.create_watch(watch_data(1)),
        lambda: access.update_watch(1, watch_data(1)),
        lambda: access.set_watch_enabled(1, False),
        lambda: access.delete_watch(1),
        lambda: access.reset_watch(1),
        lambda: access.watch(1),
    ]
    for call in calls:
        with pytest.raises(NotFoundError):
            call()
    assert access.watch(1, manage=False).id == 1


def test_only_administrators_change_owners():
    _, svc = world()
    with pytest.raises(ForbiddenError):
        Access(svc, ALICE).set_owner(1, "bob")
    with pytest.raises(NotFoundError):  # not even visible: 404 wins over 403
        Access(svc, BOB).set_owner(1, "bob")
    assert Access(svc, ROOT).set_owner(1, "bob").owner == "bob"
    assert Access(svc, ANONYMOUS_ADMIN).set_owner(1, "").owner is None


def test_creating_a_profile_makes_the_viewer_its_owner():
    _, svc = world()
    assert Access(svc, VERA).create_profile("Kid").owner == "vera"
    assert Access(svc, ANONYMOUS_ADMIN).create_profile("Anon").owner is None


def test_sharing_rules():
    _, svc = world()
    assert svc.list_shares(1) == ["vera"]
    with pytest.raises(ValidationError, match="already shared"):
        svc.add_share(1, "Vera")
    with pytest.raises(ValidationError, match="owner already"):
        svc.add_share(1, "ALICE")
    with pytest.raises(ValidationError, match="invalid user name"):
        svc.add_share(1, "bad name")
    assert svc.add_share(1, "Zed") == "zed"
    assert svc.list_shares(1) == ["vera", "zed"]
    svc.remove_share(1, "ZED")
    with pytest.raises(NotFoundError):
        svc.remove_share(1, "zed")
    assert svc.shared_profile_ids("vera") == {1} and svc.shared_profile_ids(None) == set()


def test_share_suggestions_reveal_only_relations_the_viewer_already_has():
    _, svc = world()
    svc.add_share(3, "zed")
    assert svc.known_users() == ["alice", "bob", "vera", "zed"]
    # administrators get everybody, minus the owner and those already shared with
    assert Access(svc, ROOT).share_candidates(1) == ["bob", "zed"]
    # others: only people they share with, or who share with them
    assert Access(svc, ALICE).share_candidates(1) == []  # vera is shared already; bob is a stranger
    assert Access(svc, ALICE).share_candidates(2) == ["vera"]
    assert Access(svc, BOB).share_candidates(3) == []  # zed is shared already
    mine = svc.create_profile("V", owner="vera")
    assert Access(svc, VERA).share_candidates(mine.id) == [
        "alice"
    ]  # alice shares profile 1 with her
    for who, pid in ((VERA, 1), (BOB, 1)):  # not manageable: not even suggestions
        with pytest.raises(NotFoundError):
            Access(svc, who).share_candidates(pid)


def test_deleting_a_profile_removes_its_shares():
    env, svc = world()
    svc.delete_profile(1)
    with env.sf() as s:
        assert list(s.scalars(select(ProfileShare))) == []
    assert svc.known_users() == ["alice", "bob"]


def test_findings_and_counts_follow_the_profile_filter():
    env, svc = world()
    for pid in (1, 2, 3, 4):
        with env.sf() as s:
            s.add(
                Finding(
                    watch_id=pid,
                    doctor_name=f"Dr {pid}",
                    city="c",
                    address="a",
                    visit_type="clinic",
                    slot=env.clock(),
                    found_at=env.clock(),
                )
            )
            s.commit()
    assert svc.count_findings() == {"open": 4, "gone": 0, "all": 4}
    assert svc.count_findings(profile_ids=[1, 3])["all"] == 2
    assert svc.count_findings(profile_ids=[])["all"] == 0
    assert [f.watch_id for f in svc.list_findings(profile_ids=[2])] == [2]
    assert svc.list_findings(profile_ids=[]) == []
    assert Access(svc, VERA).count_findings()["all"] == 1
    assert Access(svc, ALICE).count_findings([1, 3])["all"] == 1  # 3 is narrowed away
    assert [f.watch_id for f in Access(svc, ALICE).list_findings()] == [1, 2]
    assert Access(svc, BOB).list_findings([1, 2]) == []
    assert [w.id for w in Access(svc, ALICE).list_watches([2, 4])] == [2]


def test_destination_counts_only_cover_managed_profiles():
    _, svc = world()
    svc.create_channel(1, "email", "a@b.test")
    svc.create_channel(3, "email", "b@b.test")
    assert Access(svc, VERA).destination_counts() == {}
    assert Access(svc, ALICE).destination_counts() == {1: 1, 2: 0}
    assert Access(svc, ROOT).destination_counts() == {1: 1, 2: 0, 3: 1, 4: 0}


def test_the_engine_ignores_ownership():
    env, svc = world()
    env.provider.results["A"] = [offer()]
    for watch in svc.list_watches():  # owned, ownerless and shared alike
        assert asyncio.run(svc.run_watch_now(watch.id)).ok
    assert svc.count_findings()["all"] == 4


# ------------------------------------------------------------------ migration

OLD_PROFILES = "CREATE TABLE profiles (id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL, credentials_secret VARCHAR(200))"


def test_migration_adds_the_owner_column_index_and_share_table(tmp_path):
    path = tmp_path / "old.db"
    engine = make_engine(path)
    with engine.begin() as connection:
        connection.execute(text(OLD_PROFILES))
        connection.execute(text("INSERT INTO profiles (id, name) VALUES (1, 'Dana'), (2, 'Eli')"))
    assert "profiles.owner" in migrate(engine)
    indexes = {row["name"] for row in inspect(engine).get_indexes("profiles")}
    assert "ix_profiles_owner" in indexes
    sf = open_database(path)  # the real startup path: creates profile_shares too
    with sf() as s:
        assert [p.owner for p in s.scalars(select(Profile).order_by(Profile.id))] == [None, None]
        assert list(s.scalars(select(ProfileShare))) == []
    assert "profile_shares" in inspect(sf.kw["bind"]).get_table_names()
    # nobody owns the old profiles: only administrators see them until one is assigned
    svc = Service(sf, None, {})  # type: ignore[arg-type]
    assert Access(svc, ALICE).roles() == {}
    assert set(Access(svc, ROOT).roles()) == {1, 2}
    assert migrate(sf.kw["bind"]) == []
