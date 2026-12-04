"""Shared contracts between modules. Owned by the lead; modules must not change this file.

All datetimes are naive and mean Israel local time (Asia/Jerusalem), exactly as
Maccabi returns them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable


class VisitType(StrEnum):
    CLINIC = "clinic"
    REMOTE = "remote"


@dataclass(frozen=True)
class City:
    code: str
    name: str


@dataclass(frozen=True)
class Specialty:
    code: str
    name: str


@dataclass(frozen=True)
class Offer:
    """Free appointment slots of one doctor at one clinic for one visit type."""

    doctor_id: str  # stable per doctor+clinic within a provider
    doctor_name: str  # display name including title
    city_code: str
    city_name: str
    address: str
    visit_type: VisitType
    slots: tuple[datetime, ...]  # sorted ascending, at least one
    booking_url: str | None
    source: str  # provider name: "public" | "member"
    # Source-specific identifiers needed to look the doctor up elsewhere, e.g. the
    # member portal: "object_id", "employee_id", "object_type", "summons_type".
    refs: Mapping[str, str] = field(default_factory=dict, compare=False, hash=False)


@dataclass(frozen=True)
class DoctorInfo:
    """One doctor of a directory search, whether or not they have a free slot."""

    employee_id: str  # the person (Maccabi EmployeeNumber), the same across clinics
    name: str  # display name including title
    city_name: str
    address: str


class ProviderError(Exception):
    """Transient or unknown failure of the data source."""


class ProviderBlockedError(ProviderError):
    """The source answered with a bot challenge or block page instead of data."""


class ProviderAuthError(ProviderError):
    """Login failed. Must not be retried automatically."""


@runtime_checkable
class AppointmentProvider(Protocol):
    name: str

    async def list_cities(self) -> list[City]: ...

    async def list_specialties(self) -> list[Specialty]: ...

    async def search(self, specialty_code: str, city_code: str) -> list[Offer]:
        """All doctors of the specialty in the city that have a free slot.

        Returns offers for every visit type; callers filter. Fetches all result
        pages. Raises ProviderError subclasses on failure.
        """
        ...

    async def list_doctors(self, specialty_code: str, city_code: str) -> list[DoctorInfo]:
        """All doctors of the specialty in the city, including those without a free slot."""
        ...


@runtime_checkable
class SlotDetailProvider(Protocol):
    """Fetches every free slot of one doctor through a logged-in member session.

    Read-only by contract: implementations must never confirm, move or cancel
    an appointment.
    """

    name: str

    async def fetch_slots(self, credentials_ref: str, offer: Offer) -> tuple[datetime, ...]:
        """All free slots for ``offer``'s doctor and clinic, sorted ascending.

        ``credentials_ref`` names a secret (never the credentials themselves).
        Raises ProviderAuthError when login fails (callers must not retry
        automatically), ProviderBlockedError on a bot challenge, ProviderError
        otherwise. May return an empty tuple if the slot is already gone.
        """
        ...


@dataclass(frozen=True)
class Notification:
    subject: str  # short single line
    body: str  # plain text, may contain newlines and URLs


class NotifierError(Exception):
    """Delivery failed."""


@runtime_checkable
class Notifier(Protocol):
    kind: str  # "telegram" | "email"

    async def send(self, target: str, notification: Notification) -> None:
        """Deliver to target (Telegram chat id or email address).

        Raises NotifierError on failure.
        """
        ...
