"""Pure notification decision logic. No I/O."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from tor_finder.contracts import Offer

StateKey = tuple[str, str]  # (doctor_id, visit type value: "clinic" | "remote")


@dataclass(frozen=True)
class DoctorSnapshot:
    """What we remember about one doctor+visit type of a watch."""

    earliest_seen: datetime | None
    notified: datetime | None  # earliest slot already notified


# How the slots of a finding in a hybrid watch were obtained (None: not a hybrid watch).
DETAIL_MEMBER = "member"  # the list came from the member portal
DETAIL_SINGLE = "single"  # only the earliest public slot is known (remote, over the cap, ...)
DETAIL_UNAVAILABLE = "unavailable"  # the member portal was asked or skipped because of a failure


@dataclass(frozen=True)
class NewFinding:
    offer: Offer
    slot: datetime  # the decisive slot: the earliest public one
    # Hybrid mode, filled in by the engine after ``decide``; they never affect de-duplication.
    detail: str | None = None
    member_slots: tuple[datetime, ...] = ()  # sorted; non-empty only when detail == "member"


@dataclass(frozen=True)
class DecisionResult:
    new_findings: tuple[NewFinding, ...]
    # New state for every key that is present in the results or was in `states`.
    # Keys that disappeared get DoctorSnapshot(None, None) (callers may delete them).
    updated_states: dict[StateKey, DoctorSnapshot]


def state_key(offer: Offer) -> StateKey:
    return (offer.doctor_id, offer.visit_type.value)


def employee_number(offer: Offer) -> str:
    """The doctor as a person: ``refs["employee_id"]``, else the part of ``doctor_id`` before "-".

    ``Offer.doctor_id`` is per doctor and clinic (``"{EmployeeNumber}-{PositionId}"``), so it
    cannot identify a doctor who works in several clinics.
    """
    return offer.refs.get("employee_id") or offer.doctor_id.split("-", 1)[0]


def filter_offers_by_doctors(offers: Iterable[Offer], doctor_ids: Collection[str]) -> list[Offer]:
    """Offers of the given doctors (by employee number); all offers when ``doctor_ids`` is empty."""
    offers = list(offers)
    if not doctor_ids:
        return offers
    return [offer for offer in offers if employee_number(offer) in doctor_ids]


def decide(
    offers: Iterable[Offer],
    states: Mapping[StateKey, DoctorSnapshot],
    *,
    visit_type: str,
    not_later_than: date | None,
    city_order: Sequence[str],
) -> DecisionResult:
    """Decide which offers are new findings.

    ``visit_type`` is "clinic", "remote" or "any". Only the earliest slot of each
    (doctor, visit type) counts. A qualifying slot (date <= ``not_later_than``)
    is a finding when it is earlier than the notified one or nothing was notified.
    A notified value is cleared when the doctor disappears or their earliest slot
    moved later than it; a later slot is then judged as if nothing was notified.
    Findings are sorted by slot, ties by city position in ``city_order``.
    """
    best: dict[StateKey, tuple[Offer, datetime]] = {}
    for offer in offers:
        if not offer.slots:
            continue
        if visit_type != "any" and offer.visit_type.value != visit_type:
            continue
        slot = min(offer.slots)
        key = state_key(offer)
        if key not in best or slot < best[key][1]:
            best[key] = (offer, slot)

    findings: list[NewFinding] = []
    updated: dict[StateKey, DoctorSnapshot] = {}
    for key, (offer, slot) in best.items():
        previous = states.get(key)
        notified = previous.notified if previous else None
        if notified is not None and slot > notified:
            notified = None
        qualifies = not_later_than is None or slot.date() <= not_later_than
        if qualifies and (notified is None or slot < notified):
            findings.append(NewFinding(offer=offer, slot=slot))
            notified = slot
        updated[key] = DoctorSnapshot(earliest_seen=slot, notified=notified)

    for key in states:
        if key not in best:
            updated[key] = DoctorSnapshot(earliest_seen=None, notified=None)

    position = {code: index for index, code in enumerate(city_order)}
    unknown = len(position)
    findings.sort(
        key=lambda f: (f.slot, position.get(f.offer.city_code, unknown), f.offer.doctor_id)
    )
    return DecisionResult(new_findings=tuple(findings), updated_states=updated)
