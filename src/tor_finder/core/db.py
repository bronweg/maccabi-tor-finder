"""Database engine and session factory creation."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from tor_finder.core.models import Base

SessionFactory = sessionmaker[Session]


def make_engine(path: str | Path) -> Engine:
    """Create a SQLite engine for a file path (or ``":memory:"``).

    Foreign keys are enforced. Parent directories of a file path are created.
    """
    path_str = str(path)
    if path_str == ":memory:":
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    else:
        Path(path_str).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(f"sqlite:///{path_str}", connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _record) -> None:  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


def make_session_factory(engine: Engine) -> SessionFactory:
    """Session factory. Objects stay readable after commit/close (expire_on_commit=False)."""
    return sessionmaker(engine, expire_on_commit=False)


def create_all(engine: Engine) -> None:
    """Create all tables if they do not exist."""
    Base.metadata.create_all(engine)


# Columns added after the first release: (table, column, column definition for ALTER TABLE).
# Every entry must be nullable or have a default so that it can be added to a table with rows.
# Rows that exist already get the DEFAULT; ``findings.delivered`` defaults to 1 because rows
# written before delivery tracking were logged for findings that had been announced.
ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("channels", "language", "VARCHAR(10) NOT NULL DEFAULT 'en'"),
    ("findings", "delivered", "BOOLEAN NOT NULL DEFAULT 1"),
    ("findings", "doctor_id", "VARCHAR(100)"),
    ("findings", "extra_slots", "JSON"),
    ("findings", "last_seen_at", "DATETIME"),
    ("findings", "gone_at", "DATETIME"),
    ("profiles", "member_login_blocked", "BOOLEAN NOT NULL DEFAULT 0"),
    ("profiles", "member_last_error", "VARCHAR(300)"),
    ("profiles", "credentials_saved_at", "DATETIME"),
    ("profiles", "owner", "VARCHAR(64)"),
    ("watches", "detail_fail_count", "INTEGER NOT NULL DEFAULT 0"),
    ("watches", "detail_last_error", "VARCHAR(300)"),
    ("watches", "doctors", "JSON NOT NULL DEFAULT '[]'"),
)


# Run once, right after the column was added, to give existing rows a sensible value.
BACKFILLS: dict[tuple[str, str], str] = {
    ("findings", "last_seen_at"): "UPDATE findings SET last_seen_at = found_at",
}


def _migrate_channels_to_profiles(connection) -> bool:  # type: ignore[no-untyped-def]
    """Give every channel an owner profile and drop the old ``watch_channels`` association.

    Each channel goes to the profile of a watch it was attached to (a copy is made for every
    further profile it served). A channel attached to nothing goes to the profile with the
    lowest id, or is deleted if there is no profile. Enabled state, language and
    ``last_error`` are kept. Idempotent: rows that already have an owner are not touched.
    Returns True if anything was changed.
    """
    info = connection.execute(text('PRAGMA table_info("channels")')).fetchall()
    if not info:
        return False
    changed = False
    if not any(row[1] == "profile_id" for row in info):
        connection.execute(
            text(
                'ALTER TABLE "channels" ADD COLUMN "profile_id" INTEGER REFERENCES profiles(id) ON DELETE CASCADE'
            )
        )
        changed = True
    has_link = bool(connection.execute(text('PRAGMA table_info("watch_channels")')).fetchall())
    ownerless = connection.execute(
        text("SELECT id FROM channels WHERE profile_id IS NULL ORDER BY id")
    ).fetchall()
    lowest = connection.execute(text("SELECT MIN(id) FROM profiles")).scalar()
    for (channel_id,) in ownerless:
        profile_ids: list[int] = []
        if has_link:
            profile_ids = [
                row[0]
                for row in connection.execute(
                    text(
                        "SELECT DISTINCT w.profile_id FROM watch_channels wc "
                        "JOIN watches w ON w.id = wc.watch_id "
                        "WHERE wc.channel_id = :c ORDER BY w.profile_id"
                    ),
                    {"c": channel_id},
                )
            ]
        if not profile_ids and lowest is not None:
            profile_ids = [lowest]
        if not profile_ids:
            connection.execute(text("DELETE FROM channels WHERE id = :c"), {"c": channel_id})
            changed = True
            continue
        connection.execute(
            text("UPDATE channels SET profile_id = :p WHERE id = :c"),
            {"p": profile_ids[0], "c": channel_id},
        )
        for extra in profile_ids[1:]:
            connection.execute(
                text(
                    "INSERT INTO channels (profile_id, name, kind, target, enabled, language, "
                    "last_error) SELECT :p, name, kind, target, enabled, language, last_error "
                    "FROM channels WHERE id = :c"
                ),
                {"p": extra, "c": channel_id},
            )
        changed = True
    if has_link:
        connection.execute(text("DROP TABLE watch_channels"))
        changed = True
    return changed


# Indexes that a table created before the column existed does not have (``create_all`` does not
# add indexes to existing tables).
ADDED_INDEXES: tuple[tuple[str, str, str], ...] = (("ix_profiles_owner", "profiles", "owner"),)


def migrate(engine: Engine) -> list[str]:
    """Add the columns of ``ADDED_COLUMNS`` that an older database file lacks.

    Tables that do not exist are skipped (``create_all`` makes them in full). Returns the
    ``table.column`` names that were added. Nothing else about the schema is changed.
    """
    added: list[str] = []
    with engine.begin() as connection:
        for table, column, definition in ADDED_COLUMNS:
            info = connection.execute(text(f'PRAGMA table_info("{table}")')).fetchall()
            if not info or any(row[1] == column for row in info):
                continue
            connection.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {definition}'))
            added.append(f"{table}.{column}")
            if (table, column) in BACKFILLS:
                connection.execute(text(BACKFILLS[(table, column)]))
        if _migrate_channels_to_profiles(connection):
            added.append("channels.profile_id")
        for index, table, column in ADDED_INDEXES:
            if connection.execute(text(f'PRAGMA table_info("{table}")')).fetchall():
                connection.execute(
                    text(f'CREATE INDEX IF NOT EXISTS "{index}" ON "{table}" ("{column}")')
                )
    return added


def open_database(path: str | Path) -> SessionFactory:
    """Convenience: engine + tables + column migration + session factory."""
    engine = make_engine(path)
    create_all(engine)
    migrate(engine)
    return make_session_factory(engine)
