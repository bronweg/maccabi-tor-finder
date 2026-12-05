"""Service API for the web layer.

Sync methods open their own short session and return detached ORM objects
that stay readable (relationships are eagerly loaded). Methods that talk to a
provider are ``async``. Errors: ``ValidationError`` for bad input,
``NotFoundError`` for unknown ids (both subclass ``ServiceError``).
"""

from __future__ import annotations

import inspect
import logging
import os
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, DateTime, String, delete, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column, sessionmaker

from tor_finder.contracts import (
    AppointmentProvider,
    City,
    DoctorInfo,
    ProviderAuthError,
    ProviderError,
    SlotDetailProvider,
    Specialty,
)
from tor_finder.core import credentials
from tor_finder.core.engine import Clock, Engine, RunResult, _short_error, israel_now
from tor_finder.core.models import (
    DEFAULT_INTERVAL_MINUTES,
    DETAIL_PROVIDER,
    HYBRID_PROVIDER,
    MIN_INTERVAL_MINUTES,
    PROVIDER_NAMES,
    PUBLIC_PROVIDER,
    Base,
    Channel,
    ChannelKind,
    Finding,
    Profile,
    ProfileShare,
    Watch,
    WatchStatus,
    WatchVisitType,
)
from tor_finder.i18n import LANGUAGES

logger = logging.getLogger(__name__)

# Same resolution as the member provider: TOR_FINDER_SECRETS_DIR, else /run/secrets.
DEFAULT_SECRETS_DIR = "/run/secrets"
SECRETS_DIR_ENV = "TOR_FINDER_SECRETS_DIR"

FINDING_STATES = ("open", "gone", "all")
CATALOG_TTL = timedelta(days=1)
CATALOG_PROVIDER = "public"
DOCTORS_TTL = timedelta(minutes=10)
MAX_DOCTORS = 20  # doctors one watch may be limited to
DOCTOR_ID_PATTERN = re.compile(r"[0-9]{1,20}")
DOCTOR_NAME_MAX = 200
# Letters, digits, dash, underscore, dot; no path separators; must not start with a dot
# (which also rules out "." and ".."). The name is only ever a Docker secret file name.
SECRET_NAME_PATTERN = re.compile(r"(?!\.)[A-Za-z0-9._-]{1,100}")


# User names as they come from the identity provider: 1 to 64 of letters, digits and . _ - @
USERNAME_PATTERN = re.compile(r"[A-Za-z0-9._@-]{1,64}")


def normalize_username(value: str | None) -> str | None:
    """Lower-cased user name, or ``None`` if it is not a valid one."""
    text = (value or "").strip()
    if USERNAME_PATTERN.fullmatch(text) is None:
        return None
    return text.lower()


def _checked_owner(value: str | None) -> str | None:
    """Blank means "no owner"; anything else must be a valid user name (returned lower-cased)."""
    if not (value or "").strip():
        return None
    name = normalize_username(value)
    if name is None:
        raise ValidationError("invalid user name")
    return name


class ServiceError(Exception):
    pass


class ValidationError(ServiceError, ValueError):
    pass


class NotFoundError(ServiceError, LookupError):
    pass


class CatalogCache(Base):
    """Cached reference data ("cities" / "specialties")."""

    __tablename__ = "catalog_cache"

    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    fetched_at: Mapped[datetime] = mapped_column(DateTime)


@dataclass(frozen=True)
class WatchDoctor:
    """A doctor a watch is limited to: the person's employee number and a display name."""

    id: str
    name: str


@dataclass(frozen=True)
class WatchData:
    """Editable fields of a watch (used for create and full update)."""

    profile_id: int
    specialty_code: str
    specialty_name: str
    cities: Sequence[City]  # order = priority
    doctors: Sequence[WatchDoctor] = ()  # empty = all doctors
    visit_type: str = WatchVisitType.ANY.value
    not_later_than: date | None = None
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES
    provider: str = "public"
    enabled: bool = True


class Service:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        engine: Engine,
        providers: dict[str, AppointmentProvider],
        clock: Clock = israel_now,
        detail_providers: Mapping[str, SlotDetailProvider] | None = None,
        secrets_dir: Path | str | None = None,
    ) -> None:
        self._sf = session_factory
        self._engine = engine
        self._providers = providers
        self._clock = clock
        self._detail_providers = dict(detail_providers or {})
        self._secrets_dir = Path(secrets_dir) if secrets_dir is not None else None
        # (specialty code, city code) -> (fetched at, doctors); in memory only
        self._doctors_cache: dict[tuple[str, str], tuple[datetime, list[DoctorInfo]]] = {}

    def secrets_dir(self) -> Path:
        """Directory holding the credentials files (read from the environment when not injected)."""
        if self._secrets_dir is not None:
            return self._secrets_dir
        return Path(os.environ.get(SECRETS_DIR_ENV) or DEFAULT_SECRETS_DIR)

    def credentials_file_exists(self, name: str | None) -> bool:
        """True if ``name`` is a valid secret name and a regular file of that name exists.

        Existence only: the file is never opened or read.
        """
        if not name or not SECRET_NAME_PATTERN.fullmatch(name):
            return False
        return (self.secrets_dir() / name).is_file()

    # ------------------------------------------------- app-managed credentials

    def credentials_writable(self) -> bool:
        """True if the application can write credentials files (not a read-only mount)."""
        return credentials.directory_writable(self.secrets_dir())

    def credentials_state(self, profile: Profile) -> str:
        """``none``, ``app`` (profile-<id>, written by the app), ``external`` or ``missing``."""
        name = profile.credentials_secret
        if not name:
            return "none"
        if not self.credentials_file_exists(name):
            return "missing"
        return "app" if name == credentials.derived_name(profile.id) else "external"

    async def set_member_credentials(
        self, profile_id: int, id_number: str, password: str
    ) -> Profile:
        """Write ``profile-<id>`` and point the profile at it (set or replace).

        An external file the profile used before is left alone. A new login clears a block.
        Messages never contain the values; nothing is logged but the profile id and action.
        """
        id_number = (id_number or "").strip()
        if not credentials.valid_id_number(id_number):
            raise ValidationError("invalid ID number: 5 to 9 digits")
        if not credentials.valid_password(password or ""):
            raise ValidationError("invalid password: 1 to 128 characters, no line breaks")
        with self._sf() as s:
            profile = _get(s, Profile, profile_id)
            name = credentials.derived_name(profile.id)
            replaced = profile.credentials_secret == name
            try:
                credentials.write_credentials(self.secrets_dir(), name, id_number, password)
            except OSError:
                raise ValidationError("credentials directory is not writable") from None
            profile.credentials_secret = name
            profile.credentials_saved_at = self._clock()
            profile.member_login_blocked = False
            profile.member_last_error = None
            s.commit()
        await self._forget_provider_state(name)
        logger.info(
            "profile %s: member credentials %s", profile_id, "replaced" if replaced else "set"
        )
        return profile

    async def remove_member_credentials(self, profile_id: int) -> Profile:
        """Forget the profile's member login.

        Deletes the file only if the application created it (``profile-<id>``); an external
        file is never touched. Hybrid watches of the profile become public ones.
        """
        with self._sf() as s:
            profile = _get(s, Profile, profile_id)
            name = profile.credentials_secret
            if name == credentials.derived_name(profile.id):
                try:
                    credentials.remove_credentials(self.secrets_dir(), name)
                except OSError:
                    raise ValidationError("credentials directory is not writable") from None
            profile.credentials_secret = None
            profile.credentials_saved_at = None
            profile.member_login_blocked = False
            profile.member_last_error = None
            for watch in s.scalars(select(Watch).where(Watch.profile_id == profile_id)).unique():
                watch.detail_fail_count = 0
                watch.detail_last_error = None
                if watch.provider == HYBRID_PROVIDER:
                    watch.provider = PUBLIC_PROVIDER
            s.commit()
        if name:
            await self._forget_provider_state(name)
        logger.info("profile %s: member credentials removed", profile_id)
        return profile

    def can_verify_login(self) -> bool:
        """True if the detail provider can test a login (it has ``verify_login``)."""
        return callable(getattr(self._detail_providers.get(DETAIL_PROVIDER), "verify_login", None))

    async def verify_member_login(self, profile_id: int) -> str:
        """Test the profile's login: ``ok``, ``failed``, ``busy`` (try later) or ``error``.

        A rejected login blocks the profile like a failed run does; a success clears a block.
        """
        with self._sf() as s:
            ref = _get(s, Profile, profile_id).credentials_secret
        verify = getattr(self._detail_providers.get(DETAIL_PROVIDER), "verify_login", None)
        if not ref or not callable(verify):
            raise ValidationError("login test is not available")
        outcome, error = "ok", None
        try:
            result = verify(ref)
            if inspect.isawaitable(result):
                await result
        except ProviderAuthError as exc:
            outcome, error = "failed", exc
        except ProviderError as exc:
            limited = (
                getattr(exc, "retry_after", None) is not None or "rate-limit" in str(exc).lower()
            )
            outcome, error = ("busy" if limited else "error"), exc
        except Exception as exc:  # noqa: BLE001 - a provider bug must not become a 500
            outcome, error = "error", exc
        with self._sf() as s:
            profile = _get(s, Profile, profile_id)
            if outcome == "failed":
                profile.member_login_blocked = True
                profile.member_last_error = _short_error(error, ref)
            elif outcome == "ok":
                profile.member_login_blocked = False
                profile.member_last_error = None
            s.commit()
        logger.info("profile %s: login test %s", profile_id, outcome)
        return outcome

    async def _forget_provider_state(self, name: str) -> None:
        """Tell the detail provider to drop cached state for ``name`` (its ``reset``, if any)."""
        reset = getattr(self._detail_providers.get(DETAIL_PROVIDER), "reset", None)
        if callable(reset):
            result = reset(name)
            if inspect.isawaitable(result):
                await result

    def clear_invalid_credentials(self) -> list[int]:
        """Startup clean-up: forget secret names that do not match an existing file.

        A value that was typed by mistake (for example a password) must not stay stored or
        be shown. The profile's hybrid watches become public ones and its block and detail
        errors (which might quote the value) are cleared. Logs one warning per profile with
        the profile id only. Returns the ids of the changed profiles.
        """
        changed: list[int] = []
        with self._sf() as s:
            for profile in s.scalars(
                select(Profile).where(Profile.credentials_secret.is_not(None))
            ):
                if self.credentials_file_exists(profile.credentials_secret):
                    continue
                profile.credentials_secret = None
                profile.member_login_blocked = False
                profile.member_last_error = None
                for watch in s.scalars(
                    select(Watch).where(Watch.profile_id == profile.id)
                ).unique():
                    watch.detail_fail_count = 0
                    watch.detail_last_error = None
                    if watch.provider == HYBRID_PROVIDER:
                        watch.provider = PUBLIC_PROVIDER
                changed.append(profile.id)
                logger.warning(
                    "profile %s: credentials file not found; the stored name was cleared and "
                    "its hybrid watches were switched to public",
                    profile.id,
                )
            s.commit()
        return changed

    def detail_available(self) -> bool:
        """True if a slot-detail provider is configured (hybrid watches can be created)."""
        return DETAIL_PROVIDER in self._detail_providers

    # ------------------------------------------------------------- profiles

    def list_profiles(self) -> list[Profile]:
        with self._sf() as s:
            return list(s.scalars(select(Profile).order_by(Profile.id)))

    def get_profile(self, profile_id: int) -> Profile:
        with self._sf() as s:
            return _get(s, Profile, profile_id)

    def create_profile(
        self, name: str, credentials_secret: str | None = None, owner: str | None = None
    ) -> Profile:
        name = _require_text(name, "name")
        credentials_secret = self._checked_secret_name(credentials_secret)
        owner = _checked_owner(owner)
        with self._sf() as s:
            profile = Profile(name=name, credentials_secret=credentials_secret, owner=owner)
            s.add(profile)
            s.commit()
            return profile

    def update_profile(
        self, profile_id: int, name: str, credentials_secret: str | None = None
    ) -> Profile:
        name = _require_text(name, "name")
        credentials_secret = self._checked_secret_name(credentials_secret)
        with self._sf() as s:
            profile = _get(s, Profile, profile_id)
            profile.name = name
            profile.credentials_secret = credentials_secret
            s.commit()
            return profile

    def set_profile_owner(self, profile_id: int, owner: str | None) -> Profile:
        """Set or clear (blank) the owner; the name is validated and stored lower-cased."""
        owner = _checked_owner(owner)
        with self._sf() as s:
            profile = _get(s, Profile, profile_id)
            profile.owner = owner
            s.commit()
            return profile

    # --------------------------------------------------------------- sharing

    def shared_profile_ids(self, username: str | None) -> set[int]:
        """Ids of the profiles shared with ``username`` (view access)."""
        if not username:
            return set()
        with self._sf() as s:
            return set(
                s.scalars(select(ProfileShare.profile_id).where(ProfileShare.username == username))
            )

    def list_shares(self, profile_id: int) -> list[str]:
        with self._sf() as s:
            _get(s, Profile, profile_id)
            return list(
                s.scalars(
                    select(ProfileShare.username)
                    .where(ProfileShare.profile_id == profile_id)
                    .order_by(ProfileShare.username)
                )
            )

    def add_share(self, profile_id: int, username: str) -> str:
        """Grant view access. Returns the normalised name."""
        name = normalize_username(username)
        if name is None:
            raise ValidationError("invalid user name")
        with self._sf() as s:
            profile = _get(s, Profile, profile_id)
            if profile.owner == name:
                raise ValidationError("the owner already has access")
            if s.get(ProfileShare, (profile_id, name)) is not None:
                raise ValidationError("already shared with that user")
            s.add(ProfileShare(profile_id=profile_id, username=name))
            s.commit()
        logger.info("profile %s: sharing added", profile_id)
        return name

    def remove_share(self, profile_id: int, username: str) -> None:
        name = normalize_username(username)
        with self._sf() as s:
            _get(s, Profile, profile_id)
            share = s.get(ProfileShare, (profile_id, name)) if name else None
            if share is None:
                raise NotFoundError("share not found")
            s.delete(share)
            s.commit()
        logger.info("profile %s: sharing removed", profile_id)

    def known_users(self) -> list[str]:
        """Distinct owners of profiles and share targets: the people the app has heard of."""
        with self._sf() as s:
            names = set(s.scalars(select(Profile.owner).where(Profile.owner.is_not(None))))
            names |= set(s.scalars(select(ProfileShare.username)))
            return sorted(names)

    def _checked_secret_name(self, value: str | None) -> str | None:
        """Format check plus "the credentials file exists". Never echoes the value."""
        value = _validate_secret_name(value)
        if value is not None and not self.credentials_file_exists(value):
            raise ValidationError("no credentials file with that name was found")
        return value

    async def reset_member_login(self, profile_id: int) -> Profile:
        """Clear a blocked member login by hand.

        Re-enables detail fetches for the profile's watches (their detail error and
        failure count are cleared) and calls ``reset(credentials_ref)`` on the detail
        provider if it has such a method (sync or async), so that it drops any cached
        session or lock-out state. Public monitoring is not touched.
        """
        with self._sf() as s:
            profile = _get(s, Profile, profile_id)
            secret = profile.credentials_secret
            profile.member_login_blocked = False
            profile.member_last_error = None
            for watch in s.scalars(select(Watch).where(Watch.profile_id == profile_id)).unique():
                watch.detail_fail_count = 0
                watch.detail_last_error = None
            s.commit()
        provider = self._detail_providers.get(DETAIL_PROVIDER)
        reset = getattr(provider, "reset", None)
        if secret and callable(reset):
            result = reset(secret)
            if inspect.isawaitable(result):
                await result
        return profile

    def delete_profile(self, profile_id: int) -> None:
        """Also deletes the profile's watches (with states and findings) and destinations."""
        with self._sf() as s:
            profile = _get(s, Profile, profile_id)
            app_file = profile.credentials_secret == credentials.derived_name(profile.id)
            s.delete(profile)
            s.commit()
        if app_file:  # only the file the application created, never an external one
            try:
                credentials.remove_credentials(
                    self.secrets_dir(), credentials.derived_name(profile_id)
                )
            except OSError:
                logger.warning("profile %s: its credentials file could not be deleted", profile_id)

    # ------------------------------------------------------------- channels

    def list_channels(self, profile_id: int | None = None) -> list[Channel]:
        """Notification destinations, optionally only those of one profile."""
        with self._sf() as s:
            query = select(Channel).order_by(Channel.id)
            if profile_id is not None:
                query = query.where(Channel.profile_id == profile_id)
            return list(s.scalars(query))

    def get_channel(self, channel_id: int) -> Channel:
        with self._sf() as s:
            return _get(s, Channel, channel_id)

    def enabled_destination_counts(self) -> dict[int, int]:
        """``{profile_id: number of enabled destinations}`` for every profile."""
        with self._sf() as s:
            counts = {pid: 0 for pid in s.scalars(select(Profile.id))}
            for profile_id in s.scalars(
                select(Channel.profile_id).where(Channel.enabled.is_(True))
            ):
                counts[profile_id] = counts.get(profile_id, 0) + 1
            return counts

    def create_channel(
        self,
        profile_id: int,
        kind: str,
        target: str,
        *,
        enabled: bool = True,
        language: str = "en",
        name: str | None = None,
    ) -> Channel:
        """Add a destination to a profile. The target is validated for its kind."""
        kind, target = _validate_destination(kind, target)
        _validate_language(language)
        with self._sf() as s:
            profile = _get(s, Profile, profile_id)
            key = target.lower() if kind == ChannelKind.EMAIL.value else target
            for other in profile.channels:
                other_key = (
                    other.target.lower() if kind == ChannelKind.EMAIL.value else other.target
                )
                if other.kind == kind and other_key == key:
                    raise ValidationError("destination already exists")
            channel = Channel(
                profile_id=profile_id,
                name=(name or kind),
                kind=kind,
                target=target,
                enabled=enabled,
                language=language,
            )
            s.add(channel)
            s.commit()
            return channel

    def set_channel_enabled(self, channel_id: int, enabled: bool) -> Channel:
        with self._sf() as s:
            channel = _get(s, Channel, channel_id)
            channel.enabled = enabled
            s.commit()
            return channel

    def delete_channel(self, channel_id: int) -> None:
        with self._sf() as s:
            s.delete(_get(s, Channel, channel_id))
            s.commit()

    # -------------------------------------------------------------- watches

    def list_watches(
        self, profile_id: int | None = None, *, profile_ids: Collection[int] | None = None
    ) -> list[Watch]:
        with self._sf() as s:
            query = select(Watch).order_by(Watch.id)
            if profile_id is not None:
                query = query.where(Watch.profile_id == profile_id)
            if profile_ids is not None:
                query = query.where(Watch.profile_id.in_(list(profile_ids)))
            return list(s.scalars(query).unique())

    def get_watch_or_none(self, watch_id: int) -> Watch | None:
        with self._sf() as s:
            return s.get(Watch, watch_id)

    def get_watch(self, watch_id: int) -> Watch:
        with self._sf() as s:
            return _get(s, Watch, watch_id)

    def create_watch(self, data: WatchData) -> Watch:
        """Validate and create. A new watch is due immediately."""
        with self._sf() as s:
            watch = Watch()
            _apply_watch(s, watch, data, detail_available=self.detail_available())
            s.add(watch)
            s.commit()
            return _get(s, Watch, watch.id)

    def update_watch(self, watch_id: int, data: WatchData) -> Watch:
        with self._sf() as s:
            watch = _get(s, Watch, watch_id)
            _apply_watch(s, watch, data, detail_available=self.detail_available())
            s.commit()
            return _get(s, Watch, watch_id)

    def set_watch_enabled(self, watch_id: int, enabled: bool) -> Watch:
        with self._sf() as s:
            watch = _get(s, Watch, watch_id)
            watch.enabled = enabled
            s.commit()
            return watch

    def delete_watch(self, watch_id: int) -> None:
        with self._sf() as s:
            s.delete(_get(s, Watch, watch_id))
            s.commit()

    def reset_watch(self, watch_id: int) -> Watch:
        """Clear a failing state by hand (needed after an auth failure).

        Status becomes ok, fail count and error are cleared, retries are
        re-enabled and the watch is due immediately. No "recovered"
        notification is sent for a manual reset.
        """
        with self._sf() as s:
            watch = _get(s, Watch, watch_id)
            watch.status = WatchStatus.OK.value
            watch.fail_count = 0
            watch.last_error = None
            watch.retry_blocked = False
            watch.next_check_at = None
            s.commit()
            return watch

    async def run_watch_now(self, watch_id: int) -> RunResult:
        """Check a watch right now (also when disabled). Raises NotFoundError."""
        self.get_watch(watch_id)
        return await self._engine.run_watch(watch_id)

    # ------------------------------------------------------------- findings

    def list_findings(
        self,
        watch_id: int | None = None,
        limit: int = 100,
        *,
        state: str = "all",
        profile_ids: Collection[int] | None = None,
    ) -> list[Finding]:
        """Findings of one state: ``"open"`` (available at the last check), ``"gone"`` or ``"all"``.

        Open findings come first, by appointment time ascending; gone ones follow, the most
        recently vanished first.
        """
        if state not in FINDING_STATES:
            raise ValidationError(f"unknown finding state {state!r}")
        with self._sf() as s:
            result: list[Finding] = []
            if state in ("open", "all"):
                query = select(Finding).where(Finding.gone_at.is_(None))
                if watch_id is not None:
                    query = query.where(Finding.watch_id == watch_id)
                query = _of_profiles(query, profile_ids)
                query = query.order_by(Finding.slot.asc(), Finding.id.asc()).limit(limit)
                result.extend(s.scalars(query))
            if state in ("gone", "all") and len(result) < limit:
                query = select(Finding).where(Finding.gone_at.is_not(None))
                if watch_id is not None:
                    query = query.where(Finding.watch_id == watch_id)
                query = _of_profiles(query, profile_ids)
                query = query.order_by(Finding.gone_at.desc(), Finding.id.desc())
                result.extend(s.scalars(query.limit(limit - len(result))))
            return result

    def count_findings(
        self, watch_id: int | None = None, *, profile_ids: Collection[int] | None = None
    ) -> dict[str, int]:
        """Number of findings per filter: ``{"open": n, "gone": n, "all": n}``."""
        with self._sf() as s:
            query = select(func.count()).select_from(Finding)
            if watch_id is not None:
                query = query.where(Finding.watch_id == watch_id)
            query = _of_profiles(query, profile_ids)
            open_count = s.scalar(query.where(Finding.gone_at.is_(None))) or 0
            gone_count = s.scalar(query.where(Finding.gone_at.is_not(None))) or 0
            return {"open": open_count, "gone": gone_count, "all": open_count + gone_count}

    def now(self) -> datetime:
        """Current Israel local time by the service clock (for "today" decisions in views)."""
        return self._clock()

    # ------------------------------------------------------------ catalogue

    async def get_cities(self) -> list[City]:
        """Cities from the DB cache; the provider is called at most once a day."""
        items = await self._catalog("cities", "list_cities")
        return [City(code=i["code"], name=i["name"]) for i in items]

    async def get_specialties(self) -> list[Specialty]:
        """Specialties from the DB cache; the provider is called at most once a day."""
        items = await self._catalog("specialties", "list_specialties")
        return [Specialty(code=i["code"], name=i["name"]) for i in items]

    async def list_doctors(self, specialty_code: str, city_code: str) -> list[DoctorInfo]:
        """Doctors of the specialty in the city (also those without a free slot).

        Cached in memory for ``DOCTORS_TTL`` per (specialty, city); failures are not cached.
        """
        key = (specialty_code, city_code)
        now = self._clock()
        cached = self._doctors_cache.get(key)
        if cached is not None and now - cached[0] < DOCTORS_TTL:
            return list(cached[1])
        provider = self._providers.get(CATALOG_PROVIDER)
        if provider is None:
            raise ServiceError(f"provider {CATALOG_PROVIDER!r} is not configured")
        doctors = await provider.list_doctors(specialty_code, city_code)
        self._doctors_cache[key] = (now, list(doctors))
        return list(doctors)

    async def _catalog(self, key: str, method: str) -> list[dict[str, Any]]:
        now = self._clock()
        with self._sf() as s:
            cached = s.get(CatalogCache, key)
            if cached is not None and now - cached.fetched_at < CATALOG_TTL:
                return list(cached.items)
            stale = list(cached.items) if cached is not None else None
        provider = self._providers.get(CATALOG_PROVIDER)
        if provider is None:
            raise ServiceError(f"provider {CATALOG_PROVIDER!r} is not configured")
        try:
            fetched = await getattr(provider, method)()
        except Exception:
            if stale is not None:  # keep serving old data while the source is down
                return stale
            raise
        items = [{"code": i.code, "name": i.name} for i in fetched]
        with self._sf() as s:
            s.execute(delete(CatalogCache).where(CatalogCache.key == key))
            s.add(CatalogCache(key=key, items=items, fetched_at=now))
            s.commit()
        return items


# ---------------------------------------------------------------- helpers


def _of_profiles(query: Any, profile_ids: Collection[int] | None) -> Any:
    """Restrict a findings query to the watches of the given profiles (None = no restriction)."""
    if profile_ids is None:
        return query
    watch_ids = select(Watch.id).where(Watch.profile_id.in_(list(profile_ids)))
    return query.where(Finding.watch_id.in_(watch_ids))


def _get[T](session: Session, model: type[T], object_id: int) -> T:
    obj = session.get(model, object_id)
    if obj is None:
        raise NotFoundError(f"{model.__name__} {object_id} not found")
    return obj


def _require_text(value: str, field: str) -> str:
    value = (value or "").strip()
    if not value:
        raise ValidationError(f"{field} must not be empty")
    return value


def _validate_secret_name(value: str | None) -> str | None:
    """Blank means "no member login"; anything else must be a plain secret file name."""
    value = (value or "").strip()
    if not value:
        return None
    if not SECRET_NAME_PATTERN.fullmatch(value):
        raise ValidationError(
            "invalid member login secret name: use letters, digits, dash, underscore and dot"
        )
    return value


def _validate_language(language: str) -> None:
    if language not in LANGUAGES:
        raise ValidationError(f"unknown language {language!r}")


_EMAIL_PATTERN = re.compile(r"[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+")
_TELEGRAM_CHAT_ID = re.compile(r"-?[0-9]{1,20}")
EMAIL_MAX_LENGTH = 254


def _validate_destination(kind: str, target: str) -> tuple[str, str]:
    """Check ``target`` for ``kind``. Messages never repeat the target."""
    if kind not in {k.value for k in ChannelKind}:
        raise ValidationError(f"unknown channel kind {kind!r}")
    target = (target or "").strip()
    if not target:
        raise ValidationError("target must not be empty")
    if kind == ChannelKind.EMAIL.value:
        plausible = (
            len(target) <= EMAIL_MAX_LENGTH
            and all(ord(c) >= 32 and ord(c) != 127 for c in target)
            and _EMAIL_PATTERN.fullmatch(target) is not None
        )
        if not plausible:
            raise ValidationError("invalid email address")
    elif _TELEGRAM_CHAT_ID.fullmatch(target) is None:
        raise ValidationError("invalid telegram chat id")
    return kind, target


def _checked_doctors(doctors: Sequence[WatchDoctor]) -> list[dict[str, str]]:
    """Validated ``Watch.doctors`` value: duplicates by id removed (first kept)."""
    checked: dict[str, dict[str, str]] = {}
    for doctor in doctors:
        doctor_id = (doctor.id or "").strip()
        if DOCTOR_ID_PATTERN.fullmatch(doctor_id) is None:
            raise ValidationError("invalid doctor id: digits only, at most 20")
        name = (doctor.name or "").strip()
        if not name:
            raise ValidationError("doctor name must not be empty")
        if len(name) > DOCTOR_NAME_MAX:
            raise ValidationError(f"doctor name is too long: at most {DOCTOR_NAME_MAX} characters")
        checked.setdefault(doctor_id, {"id": doctor_id, "name": name})
    if len(checked) > MAX_DOCTORS:
        raise ValidationError(f"too many doctors: at most {MAX_DOCTORS}")
    return list(checked.values())


def _apply_watch(
    session: Session, watch: Watch, data: WatchData, *, detail_available: bool
) -> None:
    if data.interval_minutes < MIN_INTERVAL_MINUTES:
        raise ValidationError(f"interval must be at least {MIN_INTERVAL_MINUTES} minutes")
    if not data.cities:
        raise ValidationError("at least one city is required")
    if data.visit_type not in {v.value for v in WatchVisitType}:
        raise ValidationError(f"unknown visit type {data.visit_type!r}")
    if data.provider not in PROVIDER_NAMES:
        raise ValidationError(f"unknown provider {data.provider!r}")
    if data.provider == HYBRID_PROVIDER and not detail_available:
        raise ValidationError("hybrid mode is not available: no member slot provider is configured")
    specialty_code = _require_text(data.specialty_code, "specialty code")
    specialty_name = _require_text(data.specialty_name, "specialty name")
    cities: list[dict[str, str]] = []
    for city in data.cities:
        code = _require_text(city.code, "city code")
        if any(c["code"] == code for c in cities):
            raise ValidationError(f"duplicate city {code!r}")
        cities.append({"code": code, "name": _require_text(city.name, "city name")})
    doctors = _checked_doctors(data.doctors)
    profile = _get(session, Profile, data.profile_id)
    if data.provider == HYBRID_PROVIDER and not profile.credentials_secret:
        raise ValidationError("hybrid mode requires a member login on the profile")

    watch.profile = profile
    watch.specialty_code = specialty_code
    watch.specialty_name = specialty_name
    watch.cities = cities
    watch.doctors = doctors
    watch.visit_type = data.visit_type
    watch.not_later_than = data.not_later_than
    watch.interval_minutes = data.interval_minutes
    watch.provider = data.provider
    watch.enabled = data.enabled
