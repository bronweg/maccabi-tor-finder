"""Localised notification texts.

All wording lives in the ``notify`` catalogues
(``tor_finder/locales/notify/<lang>.json``). Doctor, city and address strings
are passed through unchanged. Every URL goes on its own line so that
right-to-left rendering cannot scramble it.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime

from tor_finder.contracts import Notification
from tor_finder.core.decision import DETAIL_SINGLE, DETAIL_UNAVAILABLE, NewFinding
from tor_finder.i18n import translate

NAMESPACE = "notify"
MAX_LISTED_SLOTS = 10  # slots listed per doctor; the rest is summarised as "and N more"
_LRM = "\u200e"  # keeps a line of digits from being reordered inside right-to-left text


def _t(lang: str, key: str, **params: object) -> str:
    return translate(NAMESPACE, lang, key, **params)


def day_groups(slots: Iterable[datetime]) -> list[tuple[str, list[str]]]:
    """Group slots by day: ``[("05.12.2026", ["09:00", "10:30"]), ...]`` in ascending order."""
    groups: list[tuple[str, list[str]]] = []
    for slot in sorted(set(slots)):
        day = slot.strftime("%d.%m.%Y")
        if not groups or groups[-1][0] != day:
            groups.append((day, []))
        groups[-1][1].append(slot.strftime("%H:%M"))
    return groups


def _slot_lines(finding: NewFinding, visit_type: str, lang: str) -> list[str]:
    if finding.member_slots:
        ordered = sorted(set(finding.member_slots))
        lines = [_t(lang, "slots_member", visit_type=visit_type)]
        lines += [
            f"{_LRM}{day}: {', '.join(times)}"
            for day, times in day_groups(ordered[:MAX_LISTED_SLOTS])
        ]
        if len(ordered) > MAX_LISTED_SLOTS:
            lines.append(_t(lang, "slots_more", count=len(ordered) - MAX_LISTED_SLOTS))
        return lines
    lines = [
        _t(
            lang,
            "finding_when",
            when=finding.slot.strftime("%d.%m.%Y %H:%M"),
            visit_type=visit_type,
        )
    ]
    if finding.detail == DETAIL_SINGLE:
        lines.append(_t(lang, "slots_single"))
    elif finding.detail == DETAIL_UNAVAILABLE:
        lines.append(_t(lang, "slots_unavailable"))
    return lines


def render_findings(label: str, findings: Sequence[NewFinding], lang: str) -> Notification:
    """New-findings message: one block per finding, in the given order."""
    blocks = []
    for number, finding in enumerate(findings, start=1):
        offer = finding.offer
        visit_type = _t(lang, f"visit_{offer.visit_type.value}")
        lines = [
            _t(lang, "finding_title", number=number, doctor=offer.doctor_name),
            _t(lang, "finding_where", address=offer.address, city=offer.city_name),
            *_slot_lines(finding, visit_type, lang),
        ]
        if offer.booking_url:
            lines.append(offer.booking_url)
        blocks.append("\n".join(lines))
    body = _t(lang, "findings_header", label=label) + "\n\n" + "\n\n".join(blocks)
    return Notification(
        subject=_t(lang, "findings_subject", count=len(findings), label=label), body=body
    )


def render_failing(label: str, error: str, lang: str) -> Notification:
    """ "Monitoring is not working" message."""
    return Notification(
        subject=_t(lang, "failing_subject", label=label),
        body=_t(lang, "failing_body", label=label, error=error),
    )


def render_recovered(label: str, lang: str) -> Notification:
    """ "Monitoring recovered" message."""
    return Notification(
        subject=_t(lang, "recovered_subject", label=label),
        body=_t(lang, "recovered_body", label=label),
    )


def render_test_notification(lang: str) -> Notification:
    """Text for the "send test notification" button of a channel."""
    return Notification(subject=_t(lang, "test_subject"), body=_t(lang, "test_body"))


def render_member_login_failed(profile_name: str, lang: str) -> Notification:
    """Sent once when the member login of a profile fails and needs attention."""
    return Notification(
        subject=_t(lang, "member_failed_subject", profile=profile_name),
        body=_t(lang, "member_failed_body", profile=profile_name),
    )


def render_telegram_linked(profile_name: str, lang: str) -> Notification:
    """Confirmation sent to a chat that has just been linked to a profile."""
    return Notification(
        subject=_t(lang, "tg_linked_subject", profile=profile_name),
        body=_t(lang, "tg_linked_body", profile=profile_name),
    )
