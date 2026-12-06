"""SQLAlchemy models. All datetimes are naive Israel local time.

Credentials are never stored here: ``Profile.credentials_secret`` is only the
*name* of a Docker secret.
"""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

MIN_INTERVAL_MINUTES = 1
DEFAULT_INTERVAL_MINUTES = 10


class ChannelKind(StrEnum):
    TELEGRAM = "telegram"
    EMAIL = "email"


class WatchVisitType(StrEnum):
    CLINIC = "clinic"
    REMOTE = "remote"
    ANY = "any"


class WatchStatus(StrEnum):
    OK = "ok"
    FAILING = "failing"


PUBLIC_PROVIDER = "public"
HYBRID_PROVIDER = "hybrid"
PROVIDER_NAMES = (PUBLIC_PROVIDER, HYBRID_PROVIDER)
# Key of the slot-detail provider (see contracts.SlotDetailProvider) used by hybrid watches.
DETAIL_PROVIDER = "member"


class Base(DeclarativeBase):
    pass


class Profile(Base):
    __tablename__ = "profiles"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    # Name of a Docker secret holding the member login; never the credentials themselves.
    credentials_secret: Mapped[str | None] = mapped_column(String(200), default=None)
    # True after the member login failed: no detail fetches for any watch of this profile
    # until reset by hand. Public monitoring is not affected.
    member_login_blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    # Short description of the login failure (no secrets); None when not blocked.
    member_last_error: Mapped[str | None] = mapped_column(String(300), default=None)
    # When the application last wrote this profile's credentials file (None for an external file).
    credentials_saved_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    # User name (lower-cased, see core.access.normalize_username) of the person who owns this
    # profile; None = nobody (visible to administrators only). Used only for access control.
    owner: Mapped[str | None] = mapped_column(String(64), default=None, index=True)

    watches: Mapped[list[Watch]] = relationship(
        back_populates="profile", cascade="all, delete-orphan"
    )
    # Where this profile's notifications go; every watch of the profile uses all enabled ones.
    channels: Mapped[list[Channel]] = relationship(
        back_populates="profile",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="Channel.id",
    )
    # People other than the owner who may see this profile's watches and findings (read-only).
    shares: Mapped[list[ProfileShare]] = relationship(
        back_populates="profile", cascade="all, delete-orphan", lazy="select"
    )


class ProfileShare(Base):
    """View access to one profile's watches and findings for a named user."""

    __tablename__ = "profile_shares"

    profile_id: Mapped[int] = mapped_column(
        ForeignKey("profiles.id", ondelete="CASCADE"), primary_key=True
    )
    username: Mapped[str] = mapped_column(String(64), primary_key=True, index=True)  # lower-cased

    profile: Mapped[Profile] = relationship(back_populates="shares")


class Channel(Base):
    __tablename__ = "channels"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Owner. (In a database migrated from the older schema the column is nullable at the SQL
    # level, but the migration gives every row an owner.)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profiles.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200))  # not shown; defaults to the kind
    kind: Mapped[str] = mapped_column(String(20))  # ChannelKind
    target: Mapped[str] = mapped_column(String(500))  # chat id or address
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Language of notifications sent to this channel (a code from i18n.LANGUAGES).
    language: Mapped[str] = mapped_column(String(10), default="en")
    # Last delivery error (target scrubbed); None after a successful delivery.
    last_error: Mapped[str | None] = mapped_column(String(300), default=None)

    profile: Mapped[Profile] = relationship(back_populates="channels")


class TelegramLink(Base):
    """A pending "Connect Telegram" code. Only a hash of the code is stored."""

    __tablename__ = "telegram_links"

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_id: Mapped[int] = mapped_column(
        ForeignKey("profiles.id", ondelete="CASCADE"), index=True
    )
    code_hash: Mapped[str] = mapped_column(String(64), index=True)  # sha256 hex
    created_at: Mapped[datetime] = mapped_column(DateTime)
    language: Mapped[str] = mapped_column(String(10), default="en")  # of the confirmation message


class Watch(Base):
    __tablename__ = "watches"

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profiles.id", ondelete="CASCADE"))
    specialty_code: Mapped[str] = mapped_column(String(50))
    specialty_name: Mapped[str] = mapped_column(String(200))
    # Ordered by priority: [{"code": ..., "name": ...}, ...]
    cities: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    # Optional filter by doctor (the person, i.e. the directory's EmployeeNumber, across all of
    # their clinics): [{"id": "<employee number>", "name": "<display name>"}, ...]. Empty = all.
    doctors: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    visit_type: Mapped[str] = mapped_column(String(10), default=WatchVisitType.ANY.value)
    not_later_than: Mapped[date | None] = mapped_column(Date, default=None)
    interval_minutes: Mapped[int] = mapped_column(Integer, default=DEFAULT_INTERVAL_MINUTES)
    provider: Mapped[str] = mapped_column(String(20), default=PUBLIC_PROVIDER)  # public | hybrid
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    # Monitoring state
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    status: Mapped[str] = mapped_column(String(10), default=WatchStatus.OK.value)
    fail_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(300), default=None)
    # True after a ProviderAuthError: no automatic retries until reset by hand.
    retry_blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    # Hybrid mode: consecutive runs whose slot-detail fetch failed, and the last such error.
    # These never change ``status``: the public alert is sent regardless.
    detail_fail_count: Mapped[int] = mapped_column(Integer, default=0)
    detail_last_error: Mapped[str | None] = mapped_column(String(300), default=None)

    profile: Mapped[Profile] = relationship(back_populates="watches", lazy="joined")
    states: Mapped[list[DoctorState]] = relationship(
        back_populates="watch", cascade="all, delete-orphan", lazy="select"
    )
    findings: Mapped[list[Finding]] = relationship(
        back_populates="watch", cascade="all, delete-orphan", lazy="select"
    )


class DoctorState(Base):
    __tablename__ = "doctor_states"
    __table_args__ = (UniqueConstraint("watch_id", "doctor_id", "visit_type"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    watch_id: Mapped[int] = mapped_column(ForeignKey("watches.id", ondelete="CASCADE"))
    doctor_id: Mapped[str] = mapped_column(String(100))
    visit_type: Mapped[str] = mapped_column(String(10))  # clinic | remote
    earliest_seen: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    notified_earliest: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    watch: Mapped[Watch] = relationship(back_populates="states")


class Finding(Base):
    __tablename__ = "findings"

    id: Mapped[int] = mapped_column(primary_key=True)
    watch_id: Mapped[int] = mapped_column(ForeignKey("watches.id", ondelete="CASCADE"), index=True)
    doctor_id: Mapped[str | None] = mapped_column(String(100), default=None)
    doctor_name: Mapped[str] = mapped_column(String(300))
    city: Mapped[str] = mapped_column(String(200))
    address: Mapped[str] = mapped_column(String(500))
    visit_type: Mapped[str] = mapped_column(String(10))
    slot: Mapped[datetime] = mapped_column(DateTime)
    booking_url: Mapped[str | None] = mapped_column(Text, default=None)
    found_at: Mapped[datetime] = mapped_column(DateTime)
    # False until at least one channel accepted the notification for this finding.
    delivered: Mapped[bool] = mapped_column(Boolean, default=False)
    # Hybrid mode: further free slots of this doctor from the member portal (ISO strings,
    # ascending, excluding ``slot``); None when only the public slot is known.
    extra_slots: Mapped[list[str] | None] = mapped_column(JSON, default=None)
    # Availability tracking, updated by every successful run of the watch. ``last_seen_at``: the
    # last run in which ``slot`` was still the doctor's earliest for this visit type.
    # ``gone_at``: set when a later successful run no longer showed it (never reopened).
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    gone_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    watch: Mapped[Watch] = relationship(back_populates="findings")
