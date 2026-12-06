"""Fakes and a ready-made app for the web tests."""

from __future__ import annotations

import random
from datetime import datetime

from fastapi.testclient import TestClient
from markupsafe import escape

from tor_finder.contracts import (
    City,
    DoctorInfo,
    Notification,
    NotifierError,
    Offer,
    ProviderError,
    Specialty,
    VisitType,
)
from tor_finder.core.db import open_database
from tor_finder.core.engine import Engine
from tor_finder.core.service import Service
from tor_finder.core.telegram_link import TelegramLinker
from tor_finder.i18n import translate
from tor_finder.web.app import create_app
from tor_finder.web.security import parse_dev_identity, parse_trusted_proxies


def tr(key: str, lang: str = "en", **params: object) -> str:
    """Catalogue text (not escaped)."""
    return translate("web", lang, key, **params)


def shows(page: str, key: str, lang: str = "en", **params: object) -> bool:
    """True if the page contains the catalogue text (HTML-escaped as Jinja does)."""
    return str(escape(tr(key, lang, **params))) in page


NOW = datetime(2026, 11, 22, 12, 0)
CITIES = [City("1", "תל אביב"), City("2", "חיפה"), City("3", "ירושלים")]
SPECIALTIES = [Specialty("S1", "עיניים"), Specialty("S2", "אורתופדיה")]


def make_offer(url: str | None = "https://example.test/book", doctor_id: str = "d1") -> Offer:
    return Offer(
        doctor_id=doctor_id,
        doctor_name="ד״ר כהן",
        city_code="1",
        city_name="תל אביב",
        address="הרצל 1",
        visit_type=VisitType.CLINIC,
        slots=(datetime(2026, 12, 1, 9, 5),),
        booking_url=url,
        source="public",
    )


class FakeProvider:
    name = "public"

    def __init__(self) -> None:
        self.results: dict[str, list[Offer]] = {}
        self.catalogue_error = False
        self.doctors: dict[str, list[DoctorInfo]] = {}  # by city code
        self.doctors_error: Exception | None = None
        self.doctor_calls: list[tuple[str, str]] = []

    async def list_cities(self) -> list[City]:
        if self.catalogue_error:
            raise ProviderError("down")
        return list(CITIES)

    async def list_specialties(self) -> list[Specialty]:
        if self.catalogue_error:
            raise ProviderError("down")
        return list(SPECIALTIES)

    async def search(self, specialty_code: str, city_code: str) -> list[Offer]:
        return list(self.results.get(city_code, []))

    async def list_doctors(self, specialty_code: str, city_code: str) -> list[DoctorInfo]:
        self.doctor_calls.append((specialty_code, city_code))
        if self.doctors_error is not None:
            raise self.doctors_error
        return list(self.doctors.get(city_code, []))


class FakeDetailProvider:
    name = "member"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.slots: tuple[datetime, ...] = ()
        self.resets: list[str] = []

    async def fetch_slots(self, credentials_ref: str, offer: Offer) -> tuple[datetime, ...]:
        self.calls.append((credentials_ref, offer.doctor_id))
        return self.slots

    def reset(self, credentials_ref: str) -> None:
        self.resets.append(credentials_ref)


class VerifyingDetailProvider(FakeDetailProvider):
    """A detail provider that can test a login; ``outcome`` is an exception to raise or None."""

    def __init__(self) -> None:
        super().__init__()
        self.outcome: Exception | None = None
        self.verified: list[str] = []

    async def verify_login(self, credentials_ref: str) -> None:
        self.verified.append(credentials_ref)
        if self.outcome is not None:
            raise self.outcome


class FakeNotifier:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.sent: list[tuple[str, Notification]] = []
        self.fail = False

    async def send(self, target: str, notification: Notification) -> None:
        if self.fail:
            raise NotifierError(f"cannot deliver to {target}")
        self.sent.append((target, notification))


class FakeTelegramNotifier(FakeNotifier):
    """A Telegram notifier that can also be linked: getMe and a queue for getUpdates."""

    def __init__(self) -> None:
        super().__init__("telegram")
        self.username = "torbot"
        self.me_error: Exception | None = None
        self.updates: list[dict] = []

    async def get_me(self) -> dict:
        if self.me_error is not None:
            raise self.me_error
        return {"id": 1, "username": self.username}

    async def get_updates(self, offset, timeout) -> list[dict]:
        batch, self.updates = self.updates, []
        return batch


class WebEnv:
    def __init__(
        self,
        tmp_path,
        *,
        with_detail: bool = True,
        credentials_form: str = "https",
        trusted_proxies: tuple = (),
        client: tuple[str, int] = ("testclient", 50000),
        verifying: bool = False,
        with_telegram: bool = True,
        auth: str = "none",
        admin_groups: tuple[str, ...] = ("admins",),
        dev_identity: str | None = None,
    ) -> None:
        self.now = NOW  # the clock of the engine and the service; tests may move it
        sf = open_database(tmp_path / "t.db")
        self.sf = sf
        self.secrets_dir = tmp_path / "secrets"
        self.secrets_dir.mkdir()
        self.detail = VerifyingDetailProvider() if verifying else FakeDetailProvider()
        detail_providers = {"member": self.detail} if with_detail else None
        self.provider = FakeProvider()
        self.telegram = FakeTelegramNotifier()
        # email deliberately not configured
        self.notifiers = {"telegram": self.telegram} if with_telegram else {}
        self.linker = (
            TelegramLinker(sf, self.telegram, clock=lambda: NOW) if with_telegram else None
        )
        engine = Engine(
            sf,
            {"public": self.provider},
            self.notifiers,
            clock=lambda: self.now,
            rng=random.Random(1),
            detail_providers=detail_providers,
        )
        self.service = Service(
            sf,
            engine,
            {"public": self.provider},
            clock=lambda: self.now,
            detail_providers=detail_providers,
            secrets_dir=self.secrets_dir,
        )
        self.app = create_app(
            self.service,
            self.notifiers,
            credentials_form=credentials_form,
            trusted_proxies=trusted_proxies,
            telegram_linker=self.linker,
            auth_mode=auth,
            admin_groups=admin_groups,
            dev_identity=parse_dev_identity(dev_identity, admin_groups),
        )
        self.client = TestClient(self.app, follow_redirects=False, client=client)

    def as_user(self, username: str | None, groups: str = "") -> None:
        """Send ``Remote-User`` / ``Remote-Groups`` with every later request of this client."""
        for header in ("Remote-User", "Remote-Groups"):
            self.client.headers.pop(header, None)
        if username is not None:
            self.client.headers["Remote-User"] = username
            if groups:
                self.client.headers["Remote-Groups"] = groups

    def secret(self, name: str) -> None:
        """Create a credentials file (content is irrelevant: the service never reads it)."""
        (self.secrets_dir / name).write_text("000000000\nnot-a-real-password\n")

    def seed_hybrid(self, secret: str = "member_dana"):
        """A profile with a member secret, a channel and a hybrid watch."""
        self.secret(secret)
        profile = self.service.create_profile("Dana", secret)
        channel = self.service.create_channel(profile.id, "telegram", "12345")
        response = self.client.post(
            "/watches",
            data={
                "profile_id": str(profile.id),
                "specialty_code": "S1",
                "city": "1",
                "visit_type": "any",
                "interval_minutes": "10",
                "provider": "hybrid",
                "enabled": "on",
            },
        )
        assert response.status_code == 303, response.text
        return profile, channel, self.service.list_watches()[0]

    def seed(self, cities: tuple[str, ...] = ("1",)):
        profile = self.service.create_profile("Dana")
        channel = self.service.create_channel(profile.id, "telegram", "12345")
        form = {
            "profile_id": str(profile.id),
            "specialty_code": "S1",
            "city": list(cities),
            "visit_type": "any",
            "interval_minutes": "10",
            "enabled": "on",
        }
        response = self.client.post("/watches", data=form)
        assert response.status_code == 303, response.text
        return profile, channel, self.service.list_watches()[0]


PROXY = ("10.0.0.5", 50000)  # the authenticating reverse proxy in forward-mode tests


def forward_env(tmp_path, **kwargs) -> WebEnv:
    """An app in ``forward`` mode whose test client connects from the trusted proxy."""
    return WebEnv(
        tmp_path,
        auth="forward",
        trusted_proxies=parse_trusted_proxies("10.0.0.0/8"),
        client=PROXY,
        **kwargs,
    )
