"""Fakes and builders shared by the core tests."""

from __future__ import annotations

import random
import tempfile
from datetime import date, datetime
from pathlib import Path

from tor_finder.contracts import (
    City,
    DoctorInfo,
    Notification,
    NotifierError,
    Offer,
    Specialty,
    VisitType,
)
from tor_finder.core.db import create_all, make_engine, make_session_factory
from tor_finder.core.engine import Engine
from tor_finder.core.models import Channel, Profile, Watch

T0 = datetime(2026, 11, 22, 12, 0)


def offer(
    doctor_id: str = "d1",
    slot: datetime | None = None,
    *,
    city_code: str = "A",
    visit_type: VisitType = VisitType.CLINIC,
    name: str = "ד״ר כהן",
    url: str | None = "https://example.test/book",
    employee_id: str | None = None,
) -> Offer:
    slot = slot or datetime(2026, 12, 1, 10, 0)
    return Offer(
        doctor_id=doctor_id,
        doctor_name=name,
        city_code=city_code,
        city_name=f"עיר {city_code}",
        address="הרצל 1",
        visit_type=visit_type,
        slots=(slot,),
        booking_url=url,
        source="public",
        refs={"employee_id": employee_id} if employee_id else {},
    )


class FakeProvider:
    name = "public"

    def __init__(self) -> None:
        self.results: dict[str, list[Offer] | Exception] = {}
        self.calls: list[tuple[str, str]] = []
        self.cities_calls = 0
        self.specialties_calls = 0
        self.doctors: dict[str, list[DoctorInfo]] = {}  # by city code
        self.doctor_calls: list[tuple[str, str]] = []

    async def list_cities(self) -> list[City]:
        self.cities_calls += 1
        return [City("A", "עיר A")]

    async def list_specialties(self) -> list[Specialty]:
        self.specialties_calls += 1
        return [Specialty("S", "עיניים")]

    async def search(self, specialty_code: str, city_code: str) -> list[Offer]:
        self.calls.append((specialty_code, city_code))
        result = self.results.get(city_code, [])
        if isinstance(result, Exception):
            raise result
        return list(result)


    async def list_doctors(self, specialty_code: str, city_code: str) -> list[DoctorInfo]:
        self.doctor_calls.append((specialty_code, city_code))
        return list(self.doctors.get(city_code, []))


class FakeDetailProvider:
    """Member-portal stand-in: ``slots`` by doctor id, or ``error`` to raise on every call."""

    name = "member"

    def __init__(self) -> None:
        self.slots: dict[str, tuple[datetime, ...]] = {}
        self.error: Exception | None = None
        self.calls: list[tuple[str, str]] = []  # (credentials_ref, doctor_id)
        self.resets: list[str] = []

    async def fetch_slots(self, credentials_ref: str, offer: Offer) -> tuple[datetime, ...]:
        self.calls.append((credentials_ref, offer.doctor_id))
        if self.error is not None:
            raise self.error
        return self.slots.get(offer.doctor_id, ())

    def reset(self, credentials_ref: str) -> None:
        self.resets.append(credentials_ref)


class FakeNotifier:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.sent: list[tuple[str, Notification]] = []
        self.fail = False

    async def send(self, target: str, notification: Notification) -> None:
        if self.fail:
            raise NotifierError(f"cannot deliver to {target}")
        self.sent.append((target, notification))


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Env:
    def __init__(self) -> None:
        db = make_engine(":memory:")
        create_all(db)
        self.sf = make_session_factory(db)
        self._secrets = tempfile.TemporaryDirectory()
        self.secrets_dir = Path(self._secrets.name)
        self.provider = FakeProvider()
        self.detail = FakeDetailProvider()
        self.telegram = FakeNotifier("telegram")
        self.email = FakeNotifier("email")
        self.clock = Clock()
        self.sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            self.sleeps.append(seconds)

        self.engine = Engine(
            self.sf,
            {"public": self.provider},
            {"telegram": self.telegram, "email": self.email},
            clock=self.clock,
            sleep=fake_sleep,
            rng=random.Random(1),
            detail_providers={"member": self.detail},
        )

    def add_watch(
        self,
        *,
        cities: tuple[str, ...] = ("A",),
        visit_type: str = "any",
        not_later_than: date | None = None,
        interval: int = 10,
        channels: tuple[str, ...] | None = None,  # default: one telegram for a new profile
        languages: dict[str, str] | None = None,
        provider: str = "public",
        secret: str | None = None,
        profile_id: int | None = None,
        doctors: tuple[tuple[str, str], ...] = (),  # (employee number, name)
    ) -> int:
        with self.sf() as s:
            existing = s.get(Profile, profile_id) if profile_id else None
            profile = existing or Profile(name="Dana", credentials_secret=secret)
            if channels is None:
                channels = () if existing else ("telegram",)
            for kind in channels:  # destinations belong to the profile
                profile.channels.append(
                    Channel(
                        name=kind,
                        kind=kind,
                        target=f"secret-{kind}-target",
                        language=(languages or {}).get(kind, "en"),
                    )
                )
            watch = Watch(
                profile=profile,
                specialty_code="S",
                specialty_name="עיניים",
                cities=[{"code": c, "name": f"עיר {c}"} for c in cities],
                doctors=[{"id": i, "name": n} for i, n in doctors],
                visit_type=visit_type,
                not_later_than=not_later_than,
                interval_minutes=interval,
                provider=provider,
            )
            s.add(watch)
            s.commit()
            return watch.id

    def secret(self, name: str) -> None:
        """Create a credentials file (content is irrelevant: the service never reads it)."""
        (self.secrets_dir / name).write_text("000000000\nnot-a-real-password\n")

    def watch(self, watch_id: int) -> Watch:
        with self.sf() as s:
            return s.get(Watch, watch_id)

    def profile(self, profile_id: int = 1) -> Profile:
        with self.sf() as s:
            return s.get(Profile, profile_id)
