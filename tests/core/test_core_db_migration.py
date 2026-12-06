"""Startup migration of developer databases created by older versions."""

from sqlalchemy import select, text

from tor_finder.core.db import ADDED_COLUMNS, make_engine, migrate, open_database
from tor_finder.core.models import Base, Channel, Finding, Profile, Watch

# Tables exactly as the very first version created them (no later columns).
OLD_SCHEMA = [
    (
        "CREATE TABLE profiles (id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL,"
        " credentials_secret VARCHAR(200))"
    ),
    (
        "CREATE TABLE channels (id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL,"
        " kind VARCHAR(20) NOT NULL, target VARCHAR(500) NOT NULL, enabled BOOLEAN NOT NULL,"
        " last_error VARCHAR(300))"
    ),
    (
        "CREATE TABLE watches (id INTEGER PRIMARY KEY, profile_id INTEGER NOT NULL,"
        " specialty_code VARCHAR(50) NOT NULL, specialty_name VARCHAR(200) NOT NULL,"
        " cities JSON NOT NULL, visit_type VARCHAR(10) NOT NULL, not_later_than DATE,"
        " interval_minutes INTEGER NOT NULL, provider VARCHAR(20) NOT NULL,"
        " enabled BOOLEAN NOT NULL, last_checked_at DATETIME, next_check_at DATETIME,"
        " status VARCHAR(10) NOT NULL, fail_count INTEGER NOT NULL, last_error VARCHAR(300),"
        " retry_blocked BOOLEAN NOT NULL)"
    ),
    (
        "CREATE TABLE findings (id INTEGER PRIMARY KEY, watch_id INTEGER NOT NULL,"
        " doctor_name VARCHAR(300) NOT NULL, city VARCHAR(200) NOT NULL,"
        " address VARCHAR(500) NOT NULL, visit_type VARCHAR(10) NOT NULL,"
        " slot DATETIME NOT NULL, booking_url TEXT, found_at DATETIME NOT NULL)"
    ),
    "INSERT INTO profiles (id, name, credentials_secret) VALUES (1, 'Dana', NULL)",
    "INSERT INTO channels (id, name, kind, target, enabled) VALUES (1, 'tg', 'telegram', '1', 1)",
    (
        "INSERT INTO watches VALUES (1, 1, 'S', 'eyes', '[]', 'any', NULL, 10, 'public', 1,"
        " NULL, NULL, 'ok', 0, NULL, 0)"
    ),
    (
        "INSERT INTO findings VALUES (1, 1, 'Dr Cohen', 'TLV', 'Herzl 1', 'clinic',"
        " '2026-12-01 10:00:00', NULL, '2026-11-22 12:00:00')"
    ),
]


def old_database(path):
    engine = make_engine(path)
    with engine.begin() as connection:
        for statement in OLD_SCHEMA:
            connection.execute(text(statement))
    return engine


def columns(engine, table):
    with engine.connect() as connection:
        return {row[1] for row in connection.execute(text(f"PRAGMA table_info({table})"))}


def test_missing_columns_are_added_and_old_rows_stay_readable(tmp_path):
    path = tmp_path / "old.db"
    engine = old_database(path)
    added = migrate(engine)
    expected = [f"{t}.{c}" for t, c, _ in ADDED_COLUMNS] + ["channels.profile_id"]
    assert sorted(added) == sorted(expected)
    for table in ("profiles", "channels", "watches", "findings"):
        assert columns(engine, table) >= {c.name for c in Base.metadata.tables[table].columns}

    sf = open_database(path)  # the real startup path, on the same file
    with sf() as s:
        profile = s.get(Profile, 1)
        assert profile.member_login_blocked is False and profile.member_last_error is None
        assert s.get(Channel, 1).language == "en" and s.get(Channel, 1).profile_id == 1
        watch = s.get(Watch, 1)
        assert watch.detail_fail_count == 0 and watch.detail_last_error is None
        finding = s.scalars(select(Finding)).one()
        assert finding.delivered is True  # logged before delivery tracking existed
        assert finding.doctor_id is None and finding.extra_slots is None
        assert finding.last_seen_at == finding.found_at and finding.gone_at is None
        finding.extra_slots = ["2026-12-02T09:00:00"]
        s.commit()
    with sf() as s:  # new rows work with the migrated columns
        assert s.scalars(select(Finding)).one().extra_slots == ["2026-12-02T09:00:00"]


def test_migration_is_idempotent_and_leaves_a_fresh_database_alone(tmp_path):
    engine = old_database(tmp_path / "old.db")
    assert migrate(engine)
    assert migrate(engine) == []
    sf = open_database(tmp_path / "new.db")
    assert migrate(sf.kw["bind"]) == []


def test_missing_tables_are_skipped(tmp_path):
    assert migrate(make_engine(tmp_path / "empty.db")) == []


def test_every_added_column_exists_in_the_models_and_is_safe_to_add():
    for table, column, definition in ADDED_COLUMNS:
        model_column = Base.metadata.tables[table].columns[column]
        assert model_column.nullable or "DEFAULT" in definition, (table, column)


# ---- channels move from watches to profiles -------------------------------------------------

CHANNELS_DDL = (
    "CREATE TABLE channels (id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL,"
    " kind VARCHAR(20) NOT NULL, target VARCHAR(500) NOT NULL, enabled BOOLEAN NOT NULL,"
    " language VARCHAR(10) NOT NULL DEFAULT 'en', last_error VARCHAR(300))"
)
LINK_DDL = (
    "CREATE TABLE watch_channels (watch_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,"
    " PRIMARY KEY (watch_id, channel_id),"
    " FOREIGN KEY(watch_id) REFERENCES watches (id) ON DELETE CASCADE,"
    " FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE CASCADE)"
)


def link_database(path, profiles, watches, channels, links):
    """An older database: channels are shared and attached to watches by ``watch_channels``.

    ``watches``: ``{watch_id: profile_id}``; ``channels``: ``{id: (kind, target, enabled,
    language, last_error)}``; ``links``: ``[(watch_id, channel_id)]``.
    """
    engine = make_engine(path)
    with engine.begin() as c:
        for ddl in (OLD_SCHEMA[0], OLD_SCHEMA[2], OLD_SCHEMA[3], CHANNELS_DDL, LINK_DDL):
            c.execute(text(ddl))
        for pid in profiles:
            c.execute(
                text("INSERT INTO profiles (id, name) VALUES (:i, :n)"), {"i": pid, "n": f"P{pid}"}
            )
        for wid, pid in watches.items():
            c.execute(
                text(
                    "INSERT INTO watches VALUES (:w, :p, 'S', 'eyes', '[]', 'any', NULL, 10,"
                    " 'hybrid', 1, NULL, NULL, 'ok', 0, NULL, 0)"
                ),
                {"w": wid, "p": pid},
            )
        for cid, (kind, target, enabled, language, error) in channels.items():
            c.execute(
                text(
                    "INSERT INTO channels (id, name, kind, target, enabled, language, last_error)"
                    " VALUES (:i, :k, :k, :t, :e, :l, :x)"
                ),
                {"i": cid, "k": kind, "t": target, "e": enabled, "l": language, "x": error},
            )
        for wid, cid in links:
            c.execute(text("INSERT INTO watch_channels VALUES (:w, :c)"), {"w": wid, "c": cid})
    return engine


def channel_rows(engine):
    with engine.connect() as c:
        return c.execute(
            text(
                "SELECT profile_id, kind, target, enabled, language, last_error"
                " FROM channels ORDER BY id"
            )
        ).fetchall()


def tables(engine):
    with engine.connect() as c:
        return {r[0] for r in c.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}


def test_live_shape_one_profile_one_enabled_telegram_channel_one_hybrid_watch(tmp_path):
    path = tmp_path / "live.db"
    engine = link_database(
        path, [1], {1: 1}, {1: ("telegram", "555", 1, "he", "old error")}, [(1, 1)]
    )
    assert "watch_channels" in tables(engine)
    sf = open_database(path)  # the real startup path
    with sf() as s:
        profile = s.get(Profile, 1)
        (channel,) = profile.channels
        assert channel.profile_id == 1 and channel.enabled is True
        assert (channel.kind, channel.target, channel.language) == ("telegram", "555", "he")
        assert channel.last_error == "old error"
        assert s.get(Watch, 1).profile_id == 1 and s.get(Watch, 1).provider == "hybrid"
    assert "watch_channels" not in tables(make_engine(path))


def test_channel_of_several_profiles_is_duplicated_per_profile(tmp_path):
    engine = link_database(
        tmp_path / "a.db",
        [1, 2, 3],
        {10: 1, 11: 2, 12: 2, 13: 3},
        {1: ("email", "a@b.test", 0, "ru", "boom")},
        [(10, 1), (11, 1), (12, 1)],  # profiles 1 and 2 (twice); profile 3 is not served
    )
    migrate(engine)
    rows = channel_rows(engine)
    assert sorted(r[0] for r in rows) == [1, 2]  # one per profile, none for the watch-less one
    assert {r[1:] for r in rows} == {("email", "a@b.test", 0, "ru", "boom")}  # all preserved
    assert "watch_channels" not in tables(engine)


def test_unattached_channel_goes_to_the_lowest_profile_or_is_deleted(tmp_path):
    engine = link_database(
        tmp_path / "b.db",
        [5, 3],
        {1: 5},
        {1: ("telegram", "1", 1, "en", None), 2: ("telegram", "2", 0, "en", None)},
        [(1, 1)],
    )
    migrate(engine)
    assert [(r[0], r[2], r[3]) for r in channel_rows(engine)] == [(5, "1", 1), (3, "2", 0)]

    empty = link_database(tmp_path / "c.db", [], {}, {1: ("telegram", "1", 1, "en", None)}, [])
    assert "channels.profile_id" in migrate(empty)
    assert channel_rows(empty) == []
    assert "watch_channels" not in tables(empty)


def test_channel_migration_is_idempotent_and_leaves_new_rows_alone(tmp_path):
    engine = link_database(
        tmp_path / "d.db",
        [1, 2],
        {1: 1, 2: 2},
        {1: ("telegram", "1", 1, "en", None)},
        [(1, 1), (2, 1)],
    )
    first = migrate(engine)
    assert "channels.profile_id" in first
    snapshot = channel_rows(engine)
    assert len(snapshot) == 2
    assert migrate(engine) == []
    assert channel_rows(engine) == snapshot
    with engine.begin() as c:  # a destination added afterwards, to another profile
        c.execute(
            text(
                "INSERT INTO channels (profile_id, name, kind, target, enabled, language)"
                " VALUES (2, 'x', 'email', 'z@z.test', 1, 'en')"
            )
        )
    assert migrate(engine) == [] and len(channel_rows(engine)) == 3


def test_a_half_finished_migration_is_completed(tmp_path):
    """profile_id exists on some rows (an interrupted run) while watch_channels still exists."""
    engine = link_database(
        tmp_path / "e.db", [1, 2], {1: 1, 2: 2}, {1: ("telegram", "1", 1, "en", None),
                                                  2: ("telegram", "2", 1, "en", None)},
        [(1, 1), (2, 2)],
    )  # fmt: skip
    with engine.begin() as c:
        c.execute(text("ALTER TABLE channels ADD COLUMN profile_id INTEGER"))
        c.execute(text("UPDATE channels SET profile_id = 1 WHERE id = 1"))
    migrate(engine)
    assert [r[0] for r in channel_rows(engine)] == [1, 2]
    assert "watch_channels" not in tables(engine)


def test_old_watches_get_an_empty_doctor_list_and_new_ones_can_hold_doctors(tmp_path):
    path = tmp_path / "old.db"
    engine = old_database(path)
    assert "doctors" not in columns(engine, "watches")
    assert "watches.doctors" in migrate(engine)
    assert "doctors" in columns(engine, "watches")

    sf = open_database(path)  # the real startup path, on the same file
    with sf() as s:
        assert s.get(Watch, 1).doctors == []  # an existing watch still watches everybody
        with engine.connect() as c:
            assert c.execute(text("SELECT doctors FROM watches WHERE id = 1")).scalar() == "[]"
        s.get(Watch, 1).doctors = [{"id": "123", "name": "Dr Cohen"}]
        s.commit()
    with sf() as s:
        assert s.get(Watch, 1).doctors == [{"id": "123", "name": "Dr Cohen"}]
