"""Member-portal provider: every free slot of one doctor through the owner's own login.

READ-ONLY BY CONSTRUCTION. The portal call that pages through months
(``odoro/dialog`` with a six-digit ``YYYYMM`` string) is the same call that books a slot
when the ``response`` is a twelve-digit ``YYYYMMDDHHMM`` string. Therefore every
``odoro/dialog`` request is built by exactly one function, :func:`build_dialog_call`,
which raises :class:`DialogGuardError` before anything is sent unless the month matches
``^\\d{6}$`` (ASCII digits only). The browser layer accepts nothing but the resulting
:class:`DialogCall` objects, which validate themselves again on construction.

The code is split into plain, browser-free parts (credentials, parsing, month guard and
range, session bookkeeping, the provider orchestration) and a thin Playwright layer
(:class:`PlaywrightPortal`). Playwright is imported lazily.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from tor_finder.contracts import (
    Offer,
    ProviderAuthError,
    ProviderBlockedError,
    ProviderError,
    VisitType,
)

log = logging.getLogger(__name__)

PORTAL_HOST = "online.maccabi4u.co.il"
LOGIN_HOST = "mac.maccabi4u.co.il"
PORTAL_URL = f"https://{PORTAL_HOST}/"
LOGOUT_URL = f"https://{PORTAL_HOST}/logout"
ROUTER_URL = f"https://{PORTAL_HOST}/sonline/appointmentOrder/NewAppointmentRouter"
SERGUIDE_URL = f"https://{PORTAL_HOST}/serguide/"
SESSION_SUFFIX = "/odoro/session"
DIALOG_SUFFIX = "/odoro/dialog"
VISIT_TYPES_SUFFIX = "/appointments/visit_types"
APPOINTMENTS_SUFFIX = "/appointments/provider_appointments"

DEFAULT_SECRETS_DIR = "/run/secrets"
SECRETS_DIR_ENV = "TOR_FINDER_SECRETS_DIR"

# Login page selectors. Evidence: the login bundle of the recorded session (see the probe).
SEL_ID_STEP1 = "#idNumber"  # first screen: ID number input
SEL_CONTINUE_STEP1 = "#chooseTypeBtn"  # first screen: "continue" (sends only the ID)
SEL_PASSWORD_LINK = "#chooseType #enterWithPassword a"  # login-type screen: "log in with password"
SEL_ID_STEP2 = "#idNumber2"  # password screen: ID number input
SEL_PASSWORD = "#password"  # password screen: password input
SEL_SUBMIT_PASSWORD = "#enterWithPasswordBtn"  # password screen: submit
SEL_FORM_ERROR = ".textError"  # inline validation / wrong-password message
ERROR_MODAL_TEXT = "רגע, משהו פה לא עבד"  # the login app's generic failure dialog title
OTP_FRAGMENTS = ("otp", "verifyhub")

_MONTH_RE = re.compile(r"[0-9]{6}")  # ASCII only, whole string (no trailing newline allowed)
_OPTION_CODE_RE = re.compile(r"[0-9]{1,2}")  # ASCII only, whole string
_DATE_RE = re.compile(r"[0-9]{8}")
_TIME_RE = re.compile(r"[0-9]{4}")
_ID_RE = re.compile(r"[0-9]{1,9}")


# --------------------------------------------------------------------------------------
# Credentials
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Credentials:
    """ID number and password. Never printed: repr and str hide everything."""

    id_number: str = field(repr=False)
    password: str = field(repr=False)

    def __repr__(self) -> str:
        return "Credentials(<hidden>)"

    __str__ = __repr__


def secrets_dir_from_env() -> Path:
    return Path(os.environ.get(SECRETS_DIR_ENV) or DEFAULT_SECRETS_DIR)


def check_credentials_ref(ref: str) -> str:
    """Reject anything that is not a plain file name. Returns the reference unchanged."""
    if (
        not isinstance(ref, str)
        or not ref
        or "/" in ref
        or "\\" in ref
        or ".." in ref
        or "\x00" in ref
    ):
        raise ProviderAuthError("invalid credentials reference (must be a plain file name)")
    return ref


def load_credentials(secrets_dir: Path | str, ref: str) -> Credentials:
    """Read ``<secrets_dir>/<ref>``: first line ID number, second line password.

    Errors name the reference only, never any file content.
    """
    check_credentials_ref(ref)
    path = Path(secrets_dir) / ref
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ProviderAuthError(f"credentials '{ref}' not found") from None
    except (OSError, UnicodeDecodeError):
        raise ProviderAuthError(f"credentials '{ref}' could not be read") from None
    lines = text.splitlines()
    id_number = lines[0].strip() if lines else ""
    password = lines[1] if len(lines) > 1 else ""
    if not _ID_RE.fullmatch(id_number) or not password.strip():
        raise ProviderAuthError(
            f"credentials '{ref}' malformed (expected ID number on line 1, password on line 2)"
        )
    return Credentials(id_number=id_number, password=password)


# --------------------------------------------------------------------------------------
# The month guard: the single place where an odoro/dialog request is built
# --------------------------------------------------------------------------------------


class GuardError(ValueError):
    """A request was refused by one of the read-only guards.

    Deliberately not a ProviderError: it signals a programming error and must never be
    swallowed by the "return partial results" handling.
    """


class DialogGuardError(GuardError):
    """A dialog request was refused because it is not a plain six-digit month."""


class OptionsGuardError(DialogGuardError):
    """An options answer was refused by its guarded builder.

    ``reason`` is a short machine-readable code: ``terminal``, ``unknown-label``,
    ``too-many``, ``limit``, ``duplicate``, ``wanted-missing``, ``no-wanted``,
    ``not-options``, ``session``, ``empty``, ``bad-code``, ``code``.
    """

    def __init__(self, message: str, reason: str = "refused") -> None:
        super().__init__(message)
        self.reason = reason


class AppointmentsGuardError(GuardError):
    """A ``provider_appointments`` request was refused by its guarded builder."""


class RequestDeniedError(GuardError):
    """An in-page request was refused by the module-level denylist / allowlist."""


def validate_month(month: object) -> str:
    """Return ``month`` if it is exactly six ASCII digits forming a valid YYYYMM."""
    if not isinstance(month, str) or not _MONTH_RE.fullmatch(month):
        raise DialogGuardError("odoro/dialog refused: response must be a six-digit YYYYMM month")
    if not 1 <= int(month[4:]) <= 12:
        raise DialogGuardError("odoro/dialog refused: month out of range")
    return month


@dataclass(frozen=True)
class DialogCall:
    """A validated ``odoro/dialog`` request.

    Exactly two shapes can exist: a six-digit month (:func:`build_dialog_call`) or a
    one-or-two-digit option code (:func:`build_option_call`). Nothing longer than six
    characters can be constructed, which excludes the twelve-digit booking value.
    """

    url: str
    headers: Mapping[str, str] = field(repr=False)
    session_id: str = field(repr=False)
    authentication: str = field(repr=False)
    month: str | None = None
    option_code: str | None = None

    def __post_init__(self) -> None:
        if (self.month is None) == (self.option_code is None):
            raise DialogGuardError("odoro/dialog refused: exactly one response kind required")
        if self.month is not None:
            validate_month(self.month)  # also guards direct construction
        elif not isinstance(self.option_code, str) or not _OPTION_CODE_RE.fullmatch(
            self.option_code
        ):
            raise DialogGuardError("odoro/dialog refused: option code must be one or two digits")
        if not self.url.endswith(DIALOG_SUFFIX):
            raise DialogGuardError("odoro/dialog refused: unexpected URL")

    @property
    def response(self) -> str:
        return self.month if self.month is not None else str(self.option_code)

    @property
    def body(self) -> str:
        return json.dumps(
            {
                "session_id": self.session_id,
                "authentication": self.authentication,
                "response": self.response,
            }
        )


def _dialog_url(capture: SessionCapture) -> str:
    base = capture.session_url.split("?", 1)[0]
    if not base.endswith(SESSION_SUFFIX):
        raise ProviderError("unexpected session URL shape")
    return base[: -len(SESSION_SUFFIX)] + DIALOG_SUFFIX


def build_dialog_call(capture: SessionCapture, month: str) -> DialogCall:
    """THE ONLY function that builds an ``odoro/dialog`` request. Raises before any request."""
    validate_month(month)
    return DialogCall(
        url=_dialog_url(capture),
        headers=dict(capture.headers),
        session_id=capture.session_id,
        authentication=capture.authentication,
        month=month,
    )


# --------------------------------------------------------------------------------------
# The PickType flow: visit types, the guarded provider_appointments builder, the denylist
# --------------------------------------------------------------------------------------

# No in-page request may ever go to a path containing one of these (they book, change,
# move, or join a waiting list).
FORBIDDEN_PATH_PARTS = (
    "summon_appointment",
    "update_appointment",
    "replace_for_different_provider",
    "waiting",
    "confirm",
)
ALLOWED_POST_SUFFIXES = (APPOINTMENTS_SUFFIX, DIALOG_SUFFIX)
APPOINTMENT_BODY_KEYS = (
    "object_type",
    "object_id",
    "employee_id",
    "action_type",
    "visit_type",
    "query_month",
    "query_date",
    "from_time",
    "to_time",
    "last_period_date",
)
RESULT_OK_CODES = ("00", "F4")  # F4: no free appointments in the requested period


def check_request_allowed(method: str, url: str) -> None:
    """Every in-page request helper calls this first. Raises before anything is sent."""
    if method != "POST":
        raise RequestDeniedError("in-page request refused: only POST to read endpoints")
    low = url.lower()
    for bad in FORBIDDEN_PATH_PARTS:
        if bad in low:
            raise RequestDeniedError("in-page request refused: forbidden endpoint")
    parts = urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() != PORTAL_HOST:
        raise RequestDeniedError("in-page request refused: unexpected host")
    if not any(parts.path.endswith(suffix) for suffix in ALLOWED_POST_SUFFIXES):
        raise RequestDeniedError("in-page request refused: endpoint not on the allow-list")


@dataclass(frozen=True)
class VisitTypesCapture:
    """The page's own ``appointments/visit_types`` exchange, as intercepted."""

    url: str
    status: int
    payload: Any = field(repr=False)
    request_body: Mapping[str, Any] = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)


@dataclass(frozen=True)
class VisitTypeChoice:
    code: str
    category_visit_type: int | None
    virtual_or_not: str
    index: int  # position in visit_types_eligible


def _items(value: Any) -> list[dict[str, Any]]:
    out = []
    for item in as_list(value):
        if not isinstance(item, dict):
            raise ProviderError(f"unexpected visit type entry: {describe_structure(item)}")
        out.append(item)
    return out


def _category(item: dict[str, Any]) -> int | None:
    raw = item.get("category_visit_type")
    try:
        return int(raw) if raw is not None and str(raw).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _has_error(item: dict[str, Any]) -> bool:
    code = item.get("error_code")
    if code is None:
        return False
    text = str(code).strip()
    return text not in ("", "0", "00")


def eligible_visit_types(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ProviderError(f"unexpected visit types response: {describe_structure(payload)}")
    return _items(payload.get("visit_types_eligible"))


def eligible_codes(payload: Any) -> frozenset[str]:
    return frozenset(
        str(i["code"]) for i in eligible_visit_types(payload) if i.get("code") not in (None, "")
    )


def select_visit_type(payload: Any, want: VisitType) -> VisitTypeChoice | None:
    """Pick the visit type to read slots for, from ``visit_types_eligible`` only.

    Clinic: ``virtual_or_not != "0"`` and ``category_visit_type`` not in {1, 2}; one
    candidate is used, several prefer category 3, then the first; none raises
    ProviderError. Remote: ``virtual_or_not == "0"`` and category 2 (phone); none returns
    None. Items with an ``error_code`` or ``disabled`` are skipped.
    """
    eligible = eligible_visit_types(payload)
    candidates: list[tuple[int, dict[str, Any]]] = []
    for index, item in enumerate(eligible):
        if item.get("code") in (None, "") or _has_error(item) or item.get("disabled") is True:
            continue
        virtual = str(item.get("virtual_or_not")).strip()
        category = _category(item)
        if want is VisitType.CLINIC:
            ok = virtual != "0" and category not in (1, 2)
        else:
            ok = virtual == "0" and category == 2
        if ok:
            candidates.append((index, item))
    if not candidates:
        if want is VisitType.REMOTE:
            return None
        raise ProviderError(
            f"no in-clinic visit type among {len(eligible)} eligible; "
            f"structure: {describe_structure(payload)}"
        )
    preferred = [c for c in candidates if _category(c[1]) == 3] or candidates
    index, item = preferred[0]
    return VisitTypeChoice(
        code=str(item["code"]),
        category_visit_type=_category(item),
        virtual_or_not=str(item.get("virtual_or_not")).strip(),
        index=index,
    )


@dataclass(frozen=True)
class AppointmentsCall:
    """A validated ``provider_appointments`` request. Obtain only via the builder below."""

    url: str
    headers: Mapping[str, str] = field(repr=False)
    object_type: Any = field(repr=False)
    object_id: Any = field(repr=False)
    employee_id: Any = field(repr=False)
    action_type: Any = field(repr=False)
    visit_type: str
    query_month: str | None
    allowed_visit_types: frozenset[str] = field(repr=False)

    def __post_init__(self) -> None:
        parts = urlsplit(self.url)
        if (
            parts.scheme != "https"
            or (parts.hostname or "").lower() != PORTAL_HOST
            or parts.query
            or not parts.path.endswith(APPOINTMENTS_SUFFIX)
        ):
            raise AppointmentsGuardError("provider_appointments refused: unexpected URL")
        if self.visit_type not in self.allowed_visit_types:
            raise AppointmentsGuardError("provider_appointments refused: visit type not eligible")
        if self.query_month is not None:
            try:
                validate_month(self.query_month)
            except DialogGuardError:
                raise AppointmentsGuardError(
                    "provider_appointments refused: query_month must be six digits or null"
                ) from None
        for name in ("object_type", "object_id", "employee_id", "action_type"):
            value = getattr(self, name)
            if not isinstance(value, (str, int)) or isinstance(value, bool) or value == "":
                raise AppointmentsGuardError(f"provider_appointments refused: bad {name}")
        if tuple(self.body_dict()) != APPOINTMENT_BODY_KEYS:
            raise AppointmentsGuardError("provider_appointments refused: unexpected body keys")
        check_request_allowed("POST", self.url)

    def body_dict(self) -> dict[str, Any]:
        """The body exactly as the page builds it: month paging sets the time window."""
        return {
            "object_type": self.object_type,
            "object_id": self.object_id,
            "employee_id": self.employee_id,
            "action_type": self.action_type,
            "visit_type": self.visit_type,
            "query_month": self.query_month,
            "query_date": None,
            "from_time": "0000" if self.query_month else None,
            "to_time": "2359" if self.query_month else None,
            "last_period_date": None,
        }

    @property
    def body(self) -> str:
        return json.dumps(self.body_dict())


def build_appointments_call(
    capture: VisitTypesCapture, visit_type: str, query_month: str | None
) -> AppointmentsCall:
    """THE ONLY function that builds a ``provider_appointments`` request."""
    base = capture.url.split("?", 1)[0]
    if not base.endswith(VISIT_TYPES_SUFFIX):
        raise ProviderError("unexpected visit_types URL shape")
    body = capture.request_body
    if not isinstance(body, Mapping):
        raise ProviderError("visit_types request has no usable body")
    missing = [
        k for k in ("object_type", "object_id", "employee_id", "action_type") if k not in body
    ]
    if missing:
        raise ProviderError(f"visit_types request lacks fields: {','.join(missing)}")
    return AppointmentsCall(
        url=base[: -len(VISIT_TYPES_SUFFIX)] + APPOINTMENTS_SUFFIX,
        headers=dict(capture.headers),
        object_type=body["object_type"],
        object_id=body["object_id"],
        employee_id=body["employee_id"],
        action_type=body["action_type"],
        visit_type=str(visit_type),
        query_month=query_month,
        allowed_visit_types=eligible_codes(capture.payload),
    )


_APPT_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})")


@dataclass(frozen=True)
class AppointmentsData:
    result_code: str
    first_available_date: str | None
    slots: list[datetime]


def parse_appointments_response(payload: Any) -> AppointmentsData:
    """Parse ``provider_appointments``. "00" and "F4" are success; F4 means none free."""
    if not isinstance(payload, dict):
        raise ProviderError(f"unexpected appointments response: {describe_structure(payload)}")
    code = payload.get("result_code")
    if code is None:
        messages = payload.get("messages")
        first = as_list(messages)[0] if as_list(messages) else None
        code = first.get("result_code") if isinstance(first, dict) else None
    code = str(code).strip() if code is not None else ""
    if code not in RESULT_OK_CODES:
        raise ProviderError(f"portal result code {code[:8]!r}")
    holder = payload.get("appointments")
    raw = holder.get("appointment") if isinstance(holder, dict) else holder
    slots: list[datetime] = []
    for entry in as_list(raw):
        date = entry.get("date") if isinstance(entry, dict) else None
        m = _APPT_DATE_RE.match(date) if isinstance(date, str) else None
        if m is None:
            raise ProviderError(f"unexpected appointment entry: {describe_structure(entry)}")
        try:
            slots.append(datetime(*(int(g) for g in m.groups())))
        except ValueError:
            raise ProviderError("unparseable appointment date in portal response") from None
    fad = payload.get("first_available_date")
    return AppointmentsData(
        code, fad if isinstance(fad, str) and _APPT_DATE_RE.match(fad) else None, sorted(set(slots))
    )


def appointment_months_to_fetch(first: AppointmentsData, cap: int) -> list[str]:
    """Months to request after the first (month-less) call, ``cap`` months in total.

    Continues after the latest month already present in the first response; when the
    first response is empty but names ``first_available_date``, starts at that month.
    """
    seen = sorted({f"{d.year:04d}{d.month:02d}" for d in first.slots})
    if seen:
        start = _month_index(seen[-1]) + 1
        budget = max(int(cap), 1) - len(seen)
    elif first.first_available_date:
        fad = first.first_available_date
        start = _month_index(fad[:4] + fad[5:7])
        budget = max(int(cap), 1)
    else:
        return []
    return [_month_from_index(start + i) for i in range(max(budget, 0))]


# --------------------------------------------------------------------------------------
# Answering an options notice: the second guarded builder for odoro/dialog
# --------------------------------------------------------------------------------------

# Labels (after normalisation) of the only options that are ever answered. Extend the tables
# here; anything outside them is never answered.
ACK_LABELS = ("להמשך", "המשך", "אישור")  # a notice with a single "continue" option
VISIT_TYPE_LABELS: dict[str, VisitType] = {  # a "choose the visit type" question
    "תור במרפאה": VisitType.CLINIC,
    "תור טלפוני": VisitType.REMOTE,
}
TERMINAL_LABELS = ("סיום",)  # a single "finish" option: the dialog ended without a calendar
MAX_OPTION_ANSWERS = 3
MIN_VISIT_TYPE_OPTIONS = 2
MAX_VISIT_TYPE_OPTIONS = 4


def _trim_label(text: str) -> str:
    """Trim whitespace and punctuation (including Hebrew maqaf, geresh, sof pasuq)."""

    def junk(ch: str) -> bool:
        return ch.isspace() or unicodedata.category(ch)[0] in "PZC"

    start, end = 0, len(text)
    while start < end and junk(text[start]):
        start += 1
    while end > start and junk(text[end - 1]):
        end -= 1
    return text[start:end]


def normalize_label(text: Any) -> str:
    """Trim punctuation and whitespace at the ends and collapse inner whitespace."""
    return " ".join(_trim_label(str(text)).split())


def options_items(payload: Any) -> list[Any]:
    request = payload.get("request") if isinstance(payload, dict) else None
    options = request.get("options") if isinstance(request, dict) else None
    return as_list(options.get("opt")) if isinstance(options, dict) else []


@dataclass(frozen=True)
class OptionPlan:
    code: str
    rule: str  # "acknowledgement" | "visit-type:clinic" | "visit-type:remote"


def plan_option_answer(
    previous: Any, answers_given: int, wanted: VisitType | None = None
) -> OptionPlan:
    """Decide whether (and with which code) an options response may be answered.

    Two cases only: a single acknowledgement option, or a visit-type question (2 to 4
    options, every label in :data:`VISIT_TYPE_LABELS`, the wanted type exactly once).
    Raises OptionsGuardError (with a ``reason``) in every other case.
    """
    if answers_given >= MAX_OPTION_ANSWERS:
        raise OptionsGuardError(f"at most {MAX_OPTION_ANSWERS} option answers per session", "limit")
    if session_kind(previous) != "options":
        raise OptionsGuardError("the preceding response was not an options question", "not-options")
    items = options_items(previous)
    count = len(items)
    if count == 0:
        raise OptionsGuardError("no options offered", "empty")
    if count > MAX_VISIT_TYPE_OPTIONS:
        raise OptionsGuardError(f"{count} options offered; too many to answer", "too-many")
    if not all(isinstance(i, dict) for i in items):
        raise OptionsGuardError("an option is not an object with a code", "bad-code")
    labels = [normalize_label(i.get("description", "")) for i in items]
    codes = [i.get("code") for i in items]
    if (
        not all(isinstance(c, str) and _OPTION_CODE_RE.fullmatch(c) for c in codes)
        or len(set(codes)) != count
    ):
        raise OptionsGuardError("option codes must be unique one or two digit strings", "bad-code")
    ack = {normalize_label(a) for a in ACK_LABELS}
    terminal = {normalize_label(t) for t in TERMINAL_LABELS}
    table = {normalize_label(k): v for k, v in VISIT_TYPE_LABELS.items()}
    if count == 1:
        if labels[0] in terminal:
            raise OptionsGuardError("terminal notice: the dialog ended", "terminal")
        if labels[0] in ack:
            return OptionPlan(str(codes[0]), "acknowledgement")
        raise OptionsGuardError("option label is not in any answer table", "unknown-label")
    if count < MIN_VISIT_TYPE_OPTIONS or any(label not in table for label in labels):
        raise OptionsGuardError(
            "option labels are not all in the visit-type table", "unknown-label"
        )
    if len(set(labels)) != count:
        raise OptionsGuardError("duplicate option labels", "duplicate")
    if wanted is None:
        raise OptionsGuardError("no wanted visit type for a visit-type question", "no-wanted")
    matching = [i for i, label in enumerate(labels) if table[label] is wanted]
    if not matching:
        raise OptionsGuardError("the wanted visit type is not offered", "wanted-missing")
    if len(matching) > 1:
        raise OptionsGuardError("the wanted visit type is offered more than once", "duplicate")
    return OptionPlan(str(codes[matching[0]]), f"visit-type:{wanted.value}")


def build_option_call(
    capture: SessionCapture,
    previous: Any,
    answers_given: int,
    code: Any,
    wanted: VisitType | None = None,
) -> DialogCall:
    """The second (and last) builder of ``odoro/dialog`` requests: an options answer.

    ``code`` must be exactly the code :func:`plan_option_answer` selects (so one of the
    offered codes, one or two digits) and the preceding response must belong to this
    session. Raises OptionsGuardError before any request otherwise.
    """
    plan = plan_option_answer(previous, answers_given, wanted)
    previous_sid = previous.get("session_id") if isinstance(previous, dict) else None
    if isinstance(previous_sid, str) and previous_sid and previous_sid != capture.session_id:
        raise OptionsGuardError("the options response belongs to another session", "session")
    if not isinstance(code, str) or not _OPTION_CODE_RE.fullmatch(code):
        raise OptionsGuardError("option code must be one or two digits", "bad-code")
    if code != plan.code:
        raise OptionsGuardError("option code is not the one selected by the rules", "code")
    return DialogCall(
        url=_dialog_url(capture),
        headers=dict(capture.headers),
        session_id=capture.session_id,
        authentication=capture.authentication,
        option_code=code,
    )


# --------------------------------------------------------------------------------------
# Month range
# --------------------------------------------------------------------------------------


def _month_index(month: str) -> int:
    return int(month[:4]) * 12 + int(month[4:]) - 1


def _month_from_index(index: int) -> str:
    return f"{index // 12:04d}{index % 12 + 1:02d}"


def months_to_fetch(view_month: str, first_month: str, last_month: str, cap: int) -> list[str]:
    """Months to request through the dialog, in ascending order.

    The session response already contains ``view_month``; it counts towards ``cap``
    (the maximum number of months read in total). Handles year boundaries.
    """
    for m in (view_month, first_month, last_month):
        validate_month(m)
    first, last = _month_index(first_month), _month_index(last_month)
    view = _month_index(view_month)
    budget = max(int(cap), 1) - 1
    out: list[str] = []
    index = first
    while index <= last and len(out) < budget:
        if index != view:
            out.append(_month_from_index(index))
        index += 1
    return out


# --------------------------------------------------------------------------------------
# Response parsing
# --------------------------------------------------------------------------------------


def describe_structure(value: Any, depth: int = 0) -> str:
    """Key names and value types only; never values. Used in error messages."""
    if isinstance(value, dict):
        if depth >= 4:
            return "dict"
        inner = ",".join(
            f"{str(k)[:30]}:{describe_structure(v, depth + 1)}" for k, v in value.items()
        )
        return "{" + inner[:400] + "}"
    if isinstance(value, list):
        return f"list[{describe_structure(value[0], depth + 1)}]" if value else "list[]"
    return "null" if value is None else type(value).__name__


def as_list(value: Any) -> list[Any]:
    """JSON quirk: a single object instead of a one-element list; empty values mean none."""
    if value is None or value == "" or value == {}:
        return []
    return value if isinstance(value, list) else [value]


def find_key(obj: Any, key: str, depth: int = 0) -> Any:
    """First value stored under ``key`` in nested dicts (breadth-limited depth search)."""
    if depth > 4:
        return None
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            found = find_key(v, key, depth + 1)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj[:3]:
            found = find_key(v, key, depth + 1)
            if found is not None:
                return found
    return None


def normalize_days(payload: Any) -> list[tuple[str, list[str]]]:
    """Extract ``[(YYYYMMDD, [HHMM, ...]), ...]`` from a session or dialog response.

    Looks for ``appoint`` (anywhere in the first levels), then ``days.day``. Raises
    ProviderError with a structural description when no ``appoint``/``days`` is found or
    an entry is malformed.
    """
    appoint = find_key(payload, "appoint")
    if isinstance(appoint, dict):
        days_holder: dict[str, Any] = appoint
    else:
        found = find_key(payload, "days")
        if found is None:
            raise ProviderError(f"no appointment data in response: {describe_structure(payload)}")
        days_holder = {"days": found}
    days = days_holder.get("days")
    if days is None or days == "" or days == [] or days == {}:
        return []
    if isinstance(days, dict):
        day_items = as_list(days.get("day"))
    elif isinstance(days, list):  # tolerate a bare list of day objects
        day_items = days
    else:
        raise ProviderError(f"unexpected days structure: {describe_structure(days)}")
    out: list[tuple[str, list[str]]] = []
    for day in day_items:
        if not isinstance(day, dict):
            raise ProviderError(f"unexpected day entry: {describe_structure(day)}")
        date = str(day.get("dayDate", ""))
        if not _DATE_RE.fullmatch(date):
            raise ProviderError(f"unexpected day entry: {describe_structure(day)}")
        times_holder = day.get("times")
        raw_times = times_holder.get("time") if isinstance(times_holder, dict) else times_holder
        times: list[str] = []
        for t in as_list(raw_times):
            text = str(t).strip().zfill(4) if isinstance(t, (str, int)) else ""
            if not _TIME_RE.fullmatch(text):
                raise ProviderError(f"unexpected time entry: {describe_structure(day)}")
            times.append(text)
        out.append((date, times))
    return out


def slots_from_days(days: list[tuple[str, list[str]]]) -> list[datetime]:
    out: list[datetime] = []
    for date, times in days:
        for t in times:
            try:
                out.append(datetime.strptime(date + t, "%Y%m%d%H%M"))
            except ValueError:
                raise ProviderError("unparseable date or time in portal response") from None
    return out


def _check_result(payload: Any) -> None:
    if not isinstance(payload, dict):
        raise ProviderError(f"unexpected response structure: {describe_structure(payload)}")
    result = payload.get("result")
    if result is not None and str(result) != "00":
        raise ProviderError(f"portal result code {str(result)[:8]!r}")


@dataclass(frozen=True)
class SessionData:
    session_id: str = field(repr=False)
    view_month: str
    first_month: str
    last_month: str
    slots: list[datetime]


class OptionsStepError(ProviderError):
    """The Odoro dialog opens with an options question; it is not answered automatically."""


def session_kind(payload: Any) -> str:
    """'calendar' (request.appoint), 'options' (request.options.opt) or 'other'."""
    request = payload.get("request") if isinstance(payload, dict) else None
    if not isinstance(request, dict):
        return "other"
    if isinstance(request.get("appoint"), dict):
        return "calendar"
    options = request.get("options")
    if isinstance(options, dict) and options.get("opt") is not None:
        return "options"
    return "other"


def parse_session_response(payload: Any) -> SessionData:
    _check_result(payload)
    if session_kind(payload) == "options":
        request = payload["request"]
        kind = mask_digits(str(request.get("@type")))[:30]
        count = len(as_list(request["options"]["opt"]))
        raise OptionsStepError(
            f"provider asks a question first (request type {kind!r}, {count} options)"
        )
    session_id = payload.get("session_id")
    months = find_key(payload, "months")
    if not isinstance(session_id, str) or not session_id or not isinstance(months, dict):
        raise ProviderError(f"unexpected session response: {describe_structure(payload)}")
    try:
        view = validate_month(str(months.get("view_month")))
        first = validate_month(str(months.get("first_month") or view))
        last = validate_month(str(months.get("last_month") or view))
    except DialogGuardError:
        raise ProviderError(
            f"unexpected months in session response: {describe_structure(months)}"
        ) from None
    slots = slots_from_days(normalize_days(payload))
    return SessionData(session_id, view, first, last, sorted(set(slots)))


def parse_dialog_response(payload: Any) -> list[datetime]:
    _check_result(payload)
    return sorted(set(slots_from_days(normalize_days(payload))))


# --------------------------------------------------------------------------------------
# Router URL, session expiry detection
# --------------------------------------------------------------------------------------

REF_KEYS = ("object_id", "employee_id", "object_type")


def build_router_url(refs: Mapping[str, str], now: datetime) -> str:
    missing = [k for k in REF_KEYS if not refs.get(k)]
    if missing:
        raise ProviderError(f"offer lacks portal references: {','.join(missing)}")
    params = {
        "object_id": refs["object_id"],
        "object_type": refs["object_type"],
        "employee_id": refs["employee_id"],
        "relative": "-1",
        "action_type": "1",
        "source": "1",
        "begin_date": now.strftime("%Y-%m-%dT%H:%M:%S"),
        "shaban": "false",
        "sggoback": SERGUIDE_URL,
    }
    if refs.get("summons_type"):
        params = {
            "object_id": params.pop("object_id"),
            "summon_type": refs["summons_type"],
            **params,
        }
    return f"{ROUTER_URL}?{urlencode(params)}"


def is_login_url(url: str) -> bool:
    """True for the login host and for the F5 ``/my.policy`` redirect: the session is gone."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return host == LOGIN_HOST or parts.path.startswith("/my.policy")


def is_landing_url(url: str) -> bool:
    parts = urlsplit(url)
    return (parts.hostname or "").lower() == PORTAL_HOST and parts.path.lower().startswith(
        "/sonline"
    )


def login_needs_more_input(url: str) -> bool:
    """OTP / VerifyHub screens (hash routes of the login app): not automatable, abort."""
    fragment = urlsplit(url).fragment.lower()
    return any(f in fragment for f in OTP_FRAGMENTS)


# --------------------------------------------------------------------------------------
# Masking and the diagnostic trace of the slot-fetch step
# --------------------------------------------------------------------------------------

_DIGITS_RUN_RE = re.compile(r"\d{2,}")
_MSG_DIGITS_RE = re.compile(r"HTTP \d{3}\b|\d{2,}")
_QUERY_RE = re.compile(r"\?[^\s'\")]*")
_PORTAL_DOMAIN = "maccabi4u.co.il"
FLOW_PATH_PREFIXES = (
    "/sonline/appointmentorder/newappointmentrouter",
    "/sonline/appointmentorder/newappointment/picktype",
    "/sonline/appointmentorder/newappointment/odoro",
)
TRACE_MAX_REQUESTS = 80
TRACE_MAX_NAVIGATIONS = 30
ROUTER_KEEP_PARAMS = ("summon_type", "object_type", "action_type", "source", "relative")
OFF_FLOW_GRACE_S = 3.0
_NOISE_PATH_RE = re.compile(
    r"(/log/|/log$|/ibm/log|centr[a-z]*zedlog|cls_report|/alive$|keep_alive|/timestampandhash"
    r"|\.(js|css|png|jpe?g|gif|svg|ico|woff2?|ttf|map)$"
    r"|^/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$)",
    re.IGNORECASE,
)
_BLOCK_CHECK_JS = """
() => {
  const re = /captcha|challenge|access denied|blocked|radware|robot|bot manager|חסימה|רובוט/i;
  const txt = (document.body && document.body.innerText) || '';
  if (re.test(txt.slice(0, 5000))) return true;
  return !!document.querySelector(
    'iframe[src*="captcha" i], iframe[src*="challenge" i], [id*="captcha" i], [class*="captcha" i]');
}
"""


def mask_digits(text: str) -> str:
    """Replace every run of two or more digits with ``#`` (IDs, dates, long numbers)."""
    return _DIGITS_RUN_RE.sub("#", text)


def scrub_message(text: str, limit: int = 300) -> str:
    """Make an exception message safe to store: query strings dropped, digits masked.

    Three-digit HTTP status codes written as ``HTTP 403`` are kept: they are diagnostic.
    """
    text = _QUERY_RE.sub("?...", text)
    text = _MSG_DIGITS_RE.sub(lambda m: m.group(0) if m.group(0).startswith("HTTP") else "#", text)
    return text[:limit]


def masked_path(url: str) -> str:
    """Host and path of a URL, digits masked, query and fragment dropped.

    Hosts outside ``*.maccabi4u.co.il`` are reported as ``other-host``.
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    known = host == _PORTAL_DOMAIN or host.endswith("." + _PORTAL_DOMAIN)
    return f"{host if known else 'other-host'}{mask_digits(parts.path)}"


def mask_router_url(url: str) -> str:
    """Router URL with every parameter value masked except the structural ones."""
    parts = urlsplit(url)
    pairs = []
    for item in parts.query.split("&"):
        key, _, value = item.partition("=")
        if not key:
            continue
        pairs.append(f"{key}={value if key in ROUTER_KEEP_PARAMS else '*'}")
    return f"{masked_path(url)}?{'&'.join(pairs)}"


def classify_navigation(url: str) -> str:
    """'ignore' (not http), 'login' (session gone), 'flow' (router, PickType or Odoro), 'off_flow'."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return "ignore"
    if is_login_url(url):
        return "login"
    if (parts.hostname or "").lower() == PORTAL_HOST and parts.path.lower().startswith(
        FLOW_PATH_PREFIXES
    ):
        return "flow"
    return "off_flow"


class UnsupportedFlowError(ProviderError):
    """The router sent this provider type to a flow this client does not implement."""


class PortalTrace:
    """Structure-only diagnostic trace of the slot-fetch step.

    Holds no bodies, no header values, no cookies, no query strings and no digit runs.
    """

    def __init__(self) -> None:
        self.router = ""
        self.summons_type: str | None = None
        self.object_type: str | None = None
        self.navigations: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.requests_dropped = 0
        self.html_where_json = 0
        self.odoro: list[dict[str, Any]] = []
        self.final = ""
        self.title = ""
        self.block_suspected: bool | None = None
        self.pending: list[asyncio.Future[Any]] = []

    def set_router(self, url: str) -> None:
        self.router = mask_router_url(url)
        query = dict(p.partition("=")[::2] for p in urlsplit(url).query.split("&") if p)
        self.summons_type = query.get("summon_type") or None
        self.object_type = query.get("object_type") or None

    def on_navigation(self, url: str) -> None:
        if classify_navigation(url) == "ignore":
            return
        entry = masked_path(url)
        if len(self.navigations) < TRACE_MAX_NAVIGATIONS and (
            not self.navigations or self.navigations[-1] != entry
        ):
            self.navigations.append(entry)

    def on_response(
        self, *, method: str, url: str, status: int, content_type: str, resource_type: str
    ) -> None:
        """Record an XHR/fetch response from a Maccabi host (noise filtered, capped)."""
        if resource_type not in ("xhr", "fetch"):
            return
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if not (host == _PORTAL_DOMAIN or host.endswith("." + _PORTAL_DOMAIN)):
            return
        if _NOISE_PATH_RE.search(parts.path):
            return
        if "html" in (content_type or "").lower():
            self.html_where_json += 1
        if len(self.requests) >= TRACE_MAX_REQUESTS:
            self.requests_dropped += 1
            return
        self.requests.append(
            {"method": method, "host": host, "path": mask_digits(parts.path), "status": status}
        )

    def on_odoro(self, url: str, status: int, payload: Any) -> None:
        structure = "not-json" if payload is _NOT_JSON else mask_digits(describe_structure(payload))
        self.odoro.append({"path": masked_path(url), "status": status, "structure": structure})

    def finish(self, url: str, title: str, block_suspected: bool | None) -> None:
        self.final = masked_path(url)
        self.title = mask_digits(title)[:80]
        self.block_suspected = block_suspected

    def snapshot(self) -> dict[str, Any]:
        return {
            "summons_type": self.summons_type,
            "object_type": self.object_type,
            "router": self.router,
            "navigations": list(self.navigations),
            "requests": list(self.requests),
            "requests_dropped": self.requests_dropped,
            "html_where_json": self.html_where_json > 0,
            "odoro": list(self.odoro),
            "final": self.final,
            "title": self.title,
            "block_suspected": self.block_suspected,
        }

    def short_summary(self) -> str:
        return (
            f"final={self.final or '?'} navigations={len(self.navigations)} "
            f"requests={len(self.requests)} html_for_xhr={self.html_where_json > 0} "
            f"block_suspected={self.block_suspected}"
        )


_NOT_JSON = object()


# --------------------------------------------------------------------------------------
# Session bookkeeping
# --------------------------------------------------------------------------------------


class LoginRateLimited(ProviderError):
    """The minimum interval between logins has not elapsed; ``retry_after`` is in seconds."""

    def __init__(self, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class SessionBook:
    """Login rate limit, lock-out after an auth failure and idle tracking, per reference."""

    def __init__(
        self,
        *,
        min_login_interval: float = 600.0,
        idle_timeout: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.min_login_interval = min_login_interval
        self.idle_timeout = idle_timeout
        self._clock = clock
        self._last_login: dict[str, float] = {}
        self._locked: set[str] = set()
        self._last_used: dict[str, float] = {}

    def check_login_allowed(self, ref: str) -> None:
        if ref in self._locked:
            raise ProviderAuthError(
                f"login for '{ref}' is locked after a failed attempt; call reset() after fixing it"
            )
        last = self._last_login.get(ref)
        if last is not None:
            wait = self.min_login_interval - (self._clock() - last)
            if wait > 0:
                seconds = int(wait) + 1
                raise LoginRateLimited(
                    f"login for '{ref}' rate-limited; retry in {seconds}s", retry_after=seconds
                )

    def record_login_attempt(self, ref: str) -> None:
        self._last_login[ref] = self._clock()

    def record_auth_failure(self, ref: str) -> None:
        self._locked.add(ref)

    def is_locked(self, ref: str) -> bool:
        return ref in self._locked

    def reset(self, ref: str) -> None:
        self._locked.discard(ref)
        self._last_login.pop(ref, None)

    def touch(self, ref: str) -> None:
        self._last_used[ref] = self._clock()

    def forget(self, ref: str) -> None:
        self._last_used.pop(ref, None)

    def idle_refs(self) -> list[str]:
        now = self._clock()
        return [r for r, t in self._last_used.items() if now - t >= self.idle_timeout]


# --------------------------------------------------------------------------------------
# Browser layer interfaces
# --------------------------------------------------------------------------------------


class SessionExpired(Exception):
    """The portal bounced us to the login page: the cached session is no longer valid."""


@dataclass(frozen=True)
class SessionCapture:
    """The page's own ``odoro/session`` exchange, as intercepted."""

    session_url: str
    status: int
    payload: Any = field(repr=False)
    authentication: str = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)
    carried_session_id: str = field(default="", repr=False)  # used when a response omits it

    @property
    def session_id(self) -> str:
        sid = self.payload.get("session_id") if isinstance(self.payload, dict) else None
        return sid if isinstance(sid, str) and sid else self.carried_session_id


@dataclass(frozen=True)
class PortalResponse:
    status: int
    payload: Any = field(repr=False)


class PortalSession(Protocol):
    """One logged-in browser context."""

    async def login(self, credentials: Credentials) -> None:
        """Raises ProviderAuthError unless the portal landing page was reached."""

    async def fetch_session(self, router_url: str) -> SessionCapture | VisitTypesCapture:
        """Open the router page; return the intercepted ``odoro/session`` exchange (Odoro
        flow) or ``appointments/visit_types`` exchange (PickType flow), whichever comes first.

        Raises SessionExpired when redirected to the login.
        """

    async def post_dialog(self, call: DialogCall) -> PortalResponse: ...

    async def post_appointments(self, call: AppointmentsCall) -> PortalResponse: ...

    async def release(self) -> None:
        """Close the page used by the last fetch, keeping the logged-in context."""

    async def close(self) -> None: ...


class PortalFactory(Protocol):
    async def new_session(self) -> PortalSession: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True)
class OdoroResult:
    kind: str  # "calendar" | "terminal" | "wanted-missing"
    capture: SessionCapture
    data: SessionData | None = None
    asked_visit_type: bool = False  # a visit-type question was answered on the way


async def advance_to_calendar(
    session: PortalSession,
    capture: SessionCapture,
    wanted: VisitType | None = None,
    on_options: Callable[[Any, bool, str], None] | None = None,
) -> OdoroResult:
    """Follow the Odoro dialog to the calendar, answering only what the guard allows.

    Answered: a single acknowledgement option and a visit-type question (for ``wanted``).
    A terminal notice ends the dialog (kind "terminal"); a visit-type question without
    the wanted type returns kind "wanted-missing". Every other unanswerable question
    raises OptionsStepError; any other dialog step raises ProviderError, and nothing
    further is sent. ``on_options(payload, answered, rule_or_reason)`` is called for every
    options response.
    """
    answers = 0
    asked = False
    current = capture
    while True:
        payload = current.payload
        kind = session_kind(payload)
        if kind == "calendar":
            _check_result(payload)
            return OdoroResult("calendar", current, parse_session_response(payload), asked)
        if kind != "options":
            request = payload.get("request") if isinstance(payload, dict) else None
            step = mask_digits(str(request.get("@type")))[:30] if isinstance(request, dict) else "?"
            raise ProviderError(
                f"odoro dialog continued with unsupported step {step!r}; nothing further sent: "
                f"{describe_structure(payload)}"
            )
        _check_result(payload)
        try:
            plan = plan_option_answer(payload, answers, wanted)
        except OptionsGuardError as exc:
            if on_options:
                on_options(payload, False, exc.reason)
            if exc.reason == "terminal":
                return OdoroResult("terminal", current, asked_visit_type=asked)
            if exc.reason == "wanted-missing":
                return OdoroResult("wanted-missing", current, asked_visit_type=asked)
            raise OptionsStepError(
                f"options step not answered: {exc}; structure: "
                f"{describe_structure(payload['request']['options'])}"
            ) from None
        call = build_option_call(current, payload, answers, plan.code, wanted)
        if on_options:
            on_options(payload, True, plan.rule)
        response = await session.post_dialog(call)
        answers += 1
        asked = asked or plan.rule.startswith("visit-type")
        nxt = response.payload
        if not isinstance(nxt, dict):
            raise ProviderError(f"unexpected dialog response: {describe_structure(nxt)}")
        if not isinstance(nxt.get("session_id"), str) or not nxt["session_id"]:
            nxt = {**nxt, "session_id": current.session_id}
        current = dataclasses.replace(current, payload=nxt, carried_session_id=current.session_id)


# --------------------------------------------------------------------------------------
# Provider
# --------------------------------------------------------------------------------------


@dataclass
class _Entry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    session: PortalSession | None = None


class MemberSlotProvider:
    name = "member"

    def __init__(
        self,
        secrets_dir: Path | str | None = None,
        *,
        headless: bool = True,
        max_months: int = 3,
        month_delay: float = 1.5,
        min_login_interval: float = 600.0,
        idle_timeout: float = 300.0,
        factory: PortalFactory | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now: Callable[[], datetime] | None = None,
        start_reaper: bool = True,
    ) -> None:
        self._secrets_dir = Path(secrets_dir) if secrets_dir is not None else secrets_dir_from_env()
        self._max_months = max_months
        self._month_delay = month_delay
        self._factory = factory if factory is not None else PlaywrightPortal(headless=headless)
        self._book = SessionBook(
            min_login_interval=min_login_interval, idle_timeout=idle_timeout, clock=clock
        )
        self._sleep = sleep
        self._now = now or (lambda: datetime.now(ZoneInfo("Asia/Jerusalem")).replace(tzinfo=None))
        self._entries: dict[str, _Entry] = {}
        self._start_reaper = start_reaper
        self._reaper: asyncio.Task[None] | None = None

    # -- public API ---------------------------------------------------------------

    def reset(self, credentials_ref: str) -> None:
        """Allow logging in again for this reference after an auth failure."""
        self._book.reset(credentials_ref)

    async def fetch_slots(self, credentials_ref: str, offer: Offer) -> tuple[datetime, ...]:
        check_credentials_ref(credentials_ref)
        router_url = build_router_url(offer.refs, self._now())
        self._ensure_reaper()
        entry = self._entries.setdefault(credentials_ref, _Entry())
        async with entry.lock:
            try:
                return await self._fetch_locked(credentials_ref, entry, router_url, offer)
            finally:
                self._book.touch(credentials_ref)

    async def verify_login(self, credentials_ref: str) -> None:
        """Prove that the stored credentials can log in; nothing else is requested.

        An existing session is reused as-is (there is no cheap validity probe, and asking the
        portal would mean opening a page). Otherwise exactly one login is made through the
        same path as ``fetch_slots`` (lock-out and minimum interval apply) and the session
        is kept for reuse. Raises ProviderAuthError, LoginRateLimited or ProviderError.
        """
        check_credentials_ref(credentials_ref)
        self._ensure_reaper()
        entry = self._entries.setdefault(credentials_ref, _Entry())
        async with entry.lock:
            try:
                if entry.session is None:
                    await self._login(credentials_ref, entry)
            finally:
                self._book.touch(credentials_ref)

    async def close_idle(self) -> None:
        for ref in self._book.idle_refs():
            entry = self._entries.get(ref)
            if entry is None or entry.lock.locked():
                continue
            async with entry.lock:
                await self._drop_session(ref, entry)

    async def aclose(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reaper
            self._reaper = None
        for ref, entry in list(self._entries.items()):
            async with entry.lock:
                await self._drop_session(ref, entry)
        await self._factory.aclose()

    # -- internals ----------------------------------------------------------------

    def _ensure_reaper(self) -> None:
        if self._start_reaper and self._reaper is None:
            self._reaper = asyncio.get_running_loop().create_task(self._reap_forever())

    async def _reap_forever(self) -> None:
        interval = max(self._book.idle_timeout / 2, 1.0)
        while True:
            await asyncio.sleep(interval)
            try:
                await self.close_idle()
            except Exception as exc:  # noqa: BLE001 - keep the reaper alive
                log.warning("closing idle member sessions failed: %s", type(exc).__name__)

    async def _drop_session(self, ref: str, entry: _Entry) -> None:
        session, entry.session = entry.session, None
        self._book.forget(ref)
        if session is not None:
            with contextlib.suppress(Exception):
                await session.close()

    async def _login(self, ref: str, entry: _Entry) -> PortalSession:
        self._book.check_login_allowed(ref)
        credentials = load_credentials(self._secrets_dir, ref)  # errors: no portal login made
        self._book.record_login_attempt(ref)
        session = await self._factory.new_session()
        try:
            await session.login(credentials)
        except ProviderAuthError:
            self._book.record_auth_failure(ref)
            with contextlib.suppress(Exception):
                await session.close()
            raise
        except BaseException:
            with contextlib.suppress(Exception):
                await session.close()
            raise
        finally:
            del credentials
        entry.session = session
        return session

    async def _fetch_locked(
        self, ref: str, entry: _Entry, router_url: str, offer: Offer
    ) -> tuple[datetime, ...]:
        logins = 0
        while True:
            session = entry.session
            if session is None:
                session = await self._login(ref, entry)
                logins += 1
            try:
                capture = await session.fetch_session(router_url)
                break
            except SessionExpired:
                await self._drop_session(ref, entry)
                if logins >= 1:
                    raise ProviderError("portal session expired right after login") from None
        try:
            if isinstance(capture, VisitTypesCapture):
                return await self._collect_picktype(session, capture, offer)
            return await self._collect(session, capture, offer)
        finally:
            with contextlib.suppress(Exception):
                await session.release()

    async def _collect(
        self, session: PortalSession, capture: SessionCapture, offer: Offer
    ) -> tuple[datetime, ...]:
        result = await advance_to_calendar(session, capture, offer.visit_type)
        if result.kind == "terminal":
            log.info("member portal: the dialog ended without a calendar; no details")
            return ()
        if result.kind == "wanted-missing":
            # The doctor does not offer the wanted visit type in this dialog.
            return offer.slots if offer.visit_type is VisitType.REMOTE else ()
        if offer.visit_type is VisitType.REMOTE and not result.asked_visit_type:
            return offer.slots  # a calendar without a visit-type question is not attributable
        capture, data = result.capture, result.data
        assert data is not None
        slots: set[datetime] = set(data.slots)
        months = months_to_fetch(
            data.view_month, data.first_month, data.last_month, self._max_months
        )
        for month in months:
            if self._month_delay > 0:
                await self._sleep(self._month_delay)
            try:
                call = build_dialog_call(capture, month)  # the only way to build a dialog request
                response = await session.post_dialog(call)
                slots.update(parse_dialog_response(response.payload))
            except ProviderError as exc:
                log.warning(
                    "member portal: month %s failed (%s); returning slots collected so far",
                    month,
                    type(exc).__name__,
                )
                break
        return tuple(sorted(slots))

    async def _collect_picktype(
        self, session: PortalSession, capture: VisitTypesCapture, offer: Offer
    ) -> tuple[datetime, ...]:
        choice = select_visit_type(capture.payload, offer.visit_type)
        if choice is None:  # remote offer without a phone visit type
            return offer.slots
        # First request exactly as the page builds it: no month, no time window.
        call = build_appointments_call(capture, choice.code, None)
        first = parse_appointments_response((await session.post_appointments(call)).payload)
        slots: set[datetime] = set(first.slots)
        for month in appointment_months_to_fetch(first, self._max_months):
            if self._month_delay > 0:
                await self._sleep(self._month_delay)
            try:
                call = build_appointments_call(capture, choice.code, month)
                response = await session.post_appointments(call)
                slots.update(parse_appointments_response(response.payload).slots)
            except ProviderError as exc:
                log.warning(
                    "member portal: month %s failed (%s); returning slots collected so far",
                    month,
                    type(exc).__name__,
                )
                break
        return tuple(sorted(slots))


# --------------------------------------------------------------------------------------
# Playwright layer (thin; not covered by unit tests, exercised by tools/member_probe.py)
# --------------------------------------------------------------------------------------

INSTALL_HINT = "Playwright is not installed; run: pip install 'playwright>=1.45' && playwright install chromium"
LOGIN_TIMEOUT_S = 60.0
NAV_TIMEOUT_MS = 45_000
SESSION_WAIT_S = 30.0
_LOGIN_TRACE_PATHS = ("/infosec/auth", "/infosec/response", "/saml/sp/profile/post/acs")
_DROP_HEADERS = {
    "host",
    "content-length",
    "cookie",
    "origin",
    "referer",
    "user-agent",
    "accept-encoding",
    "connection",
    "traceparent",
    "tracestate",
}

# Runs inside the portal page so cookies and origin are right. The body has already been
# validated in Python; the month is checked once more here.
_PAGE_POST_JS = """
async ({url, headers, body}) => {
  const parsed = JSON.parse(body);
  if (url.endsWith("/odoro/dialog")) {
    if (!/^([0-9]{6}|[0-9]{1,2})$/.test(parsed.response)) { throw new Error("month guard"); }
  } else if (url.endsWith("/appointments/provider_appointments")) {
    const m = parsed.query_month;
    if (parsed.query_date !== null || (m !== null && !/^[0-9]{6}$/.test(m))) {
      throw new Error("month guard");
    }
  } else { throw new Error("endpoint guard"); }
  const r = await fetch(url, {method: "POST", headers, body, credentials: "include"});
  return {status: r.status, text: await r.text()};
}
"""

_DOM_FACTS_JS = """
() => {
  const radios = [...document.querySelectorAll('[role=radio]')].map((el, i) => ({
    index: i, hook: el.getAttribute('data-hook'),
    checked: el.getAttribute('aria-checked'), disabled: el.getAttribute('aria-disabled')}));
  const btn = document.querySelector('button[class*="continueBtn"], button[class*="ContinueBtn"]');
  return {radiogroups: document.querySelectorAll('[role=radiogroup]').length, radios,
          continue_button: {present: !!btn, class: btn ? String(btn.className) : null}};
}
"""


def _import_playwright() -> Any:
    try:
        from playwright import async_api
    except ImportError:
        raise ProviderError(INSTALL_HINT) from None
    return async_api


class PlaywrightPortal:
    """Factory that owns one shared headless Chromium and creates one context per login."""

    def __init__(self, *, headless: bool = True) -> None:
        self._headless = headless
        self._pw: Any = None
        self._browser: Any = None
        self._lock = asyncio.Lock()

    async def _ensure_browser(self) -> Any:
        async with self._lock:
            if self._browser is None:
                api = _import_playwright()
                try:
                    self._pw = await api.async_playwright().start()
                    self._browser = await self._pw.chromium.launch(headless=self._headless)
                except Exception as exc:  # noqa: BLE001 - browser errors are mapped to ProviderError
                    await self._stop()
                    raise ProviderError(f"could not start browser: {type(exc).__name__}") from None
            return self._browser

    async def new_session(self) -> PlaywrightSession:
        browser = await self._ensure_browser()
        context = await browser.new_context(
            viewport={"width": 1366, "height": 850},
            locale="he-IL",
            timezone_id="Asia/Jerusalem",
        )
        context.set_default_navigation_timeout(NAV_TIMEOUT_MS)
        context.set_default_timeout(NAV_TIMEOUT_MS)
        return PlaywrightSession(context)

    async def _stop(self) -> None:
        browser, pw, self._browser, self._pw = self._browser, self._pw, None, None
        if browser is not None:
            with contextlib.suppress(Exception):
                await browser.close()
        if pw is not None:
            with contextlib.suppress(Exception):
                await pw.stop()

    async def aclose(self) -> None:
        async with self._lock:
            await self._stop()


class PlaywrightSession:
    """One logged-in browser context. Never clicks anything except what login needs."""

    def __init__(self, context: Any) -> None:
        self._context = context
        self._page: Any = None
        self.login_trace: list[tuple[str, int]] = []  # (path, HTTP status) of login calls
        self.landing_url: str = ""
        self.last_trace: PortalTrace | None = None
        self.last_post: dict[str, Any] = {}

    async def login(self, credentials: Credentials) -> None:
        step = "start"
        page = await self._context.new_page()
        page.on("response", self._trace_response)
        try:
            step = "open"
            await page.goto(PORTAL_URL, wait_until="domcontentloaded")
            step = "id"
            await page.wait_for_selector(SEL_ID_STEP1)
            await page.fill(SEL_ID_STEP1, credentials.id_number)
            await page.click(SEL_CONTINUE_STEP1)
            step = "password-link"
            await page.click(SEL_PASSWORD_LINK)
            step = "password"
            await page.wait_for_selector(SEL_PASSWORD)
            await page.fill(SEL_ID_STEP2, credentials.id_number)
            await page.fill(SEL_PASSWORD, credentials.password)
            await page.click(SEL_SUBMIT_PASSWORD)
            step = "landing"
            await self._wait_for_landing(page)
        except ProviderAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 - browser errors are mapped to ProviderError
            # Never chain: Playwright messages must not be able to carry typed values.
            raise ProviderAuthError(
                f"login did not complete at step '{step}' ({type(exc).__name__})"
            ) from None
        finally:
            with contextlib.suppress(Exception):
                await page.close()

    async def _wait_for_landing(self, page: Any) -> None:
        deadline = time.monotonic() + LOGIN_TIMEOUT_S
        while time.monotonic() < deadline:
            url = page.url
            if is_landing_url(url):
                self.landing_url = url
                return
            if login_needs_more_input(url):
                raise ProviderAuthError("login requires a one-time code or phone approval")
            if (
                await page.locator(SEL_FORM_ERROR).count()
                or await page.get_by_text(ERROR_MODAL_TEXT).count()
            ):
                raise ProviderAuthError("login rejected by the portal")
            await asyncio.sleep(0.5)
        raise ProviderAuthError("login timed out")

    def _trace_response(self, response: Any) -> None:
        path = urlsplit(response.url).path
        if path in _LOGIN_TRACE_PATHS:
            self.login_trace.append((path, response.status))

    async def fetch_session(self, router_url: str) -> SessionCapture:
        await self.release()
        page = await self._context.new_page()
        self._page = page
        trace = self.last_trace = PortalTrace()
        trace.set_router(router_url)
        try:
            return await self._fetch_session(page, trace, router_url)
        finally:
            await self._finish_trace(page, trace)

    async def _finish_trace(self, page: Any, trace: PortalTrace) -> None:
        if trace.final:  # already finished on a failure path
            return
        if trace.pending:
            await asyncio.wait(trace.pending, timeout=2.0)
        title = ""
        block: bool | None = None
        with contextlib.suppress(Exception):
            title = await page.title()
        with contextlib.suppress(Exception):
            block = bool(await page.evaluate(_BLOCK_CHECK_JS))  # boolean only, no text leaves
        trace.finish(str(getattr(page, "url", "")), title, block)
        log.debug("member portal trace: %s", trace.short_summary())

    async def _trace_odoro(self, trace: PortalTrace, response: Any) -> None:
        try:
            payload = await response.json()
        except Exception:  # noqa: BLE001 - only the fact that it is not JSON is recorded
            payload = _NOT_JSON
        trace.on_odoro(response.url, response.status, payload)

    async def _fetch_session(
        self, page: Any, trace: PortalTrace, router_url: str
    ) -> SessionCapture | VisitTypesCapture:
        loop = asyncio.get_running_loop()
        session_future: asyncio.Future[Any] = loop.create_future()
        vt_future: asyncio.Future[Any] = loop.create_future()
        off_flow_future: asyncio.Future[str] = loop.create_future()

        def on_navigated(frame: Any) -> None:
            if frame is not page.main_frame:
                return
            url = frame.url
            trace.on_navigation(url)
            if classify_navigation(url) == "off_flow" and not off_flow_future.done():
                off_flow_future.set_result(url)

        def on_response(response: Any) -> None:
            req = response.request
            trace.on_response(
                method=req.method,
                url=response.url,
                status=response.status,
                content_type=response.headers.get("content-type", ""),
                resource_type=req.resource_type,
            )
            path = urlsplit(response.url).path
            if "/odoro/" in path or "/appointments/" in path:
                trace.pending.append(asyncio.ensure_future(self._trace_odoro(trace, response)))
            if req.method == "POST" and path.endswith(SESSION_SUFFIX) and not session_future.done():
                session_future.set_result(response)
            if req.method == "POST" and path.endswith(VISIT_TYPES_SUFFIX) and not vt_future.done():
                vt_future.set_result(response)

        def on_request_failed(request: Any) -> None:
            trace.on_response(
                method=request.method,
                url=request.url,
                status=0,
                content_type="",
                resource_type=request.resource_type,
            )

        page.on("framenavigated", on_navigated)
        page.on("response", on_response)
        page.on("requestfailed", on_request_failed)
        try:
            await page.goto(router_url, wait_until="domcontentloaded")
        except Exception as exc:  # noqa: BLE001 - browser errors are mapped to ProviderError
            if is_login_url(page.url):
                raise SessionExpired from None
            if off_flow_future.done():
                raise self._off_flow_error(off_flow_future.result()) from None
            raise ProviderError(f"portal navigation failed: {type(exc).__name__}") from None
        if is_login_url(page.url):
            raise SessionExpired
        waiting = {session_future, vt_future, off_flow_future}
        done, _ = await asyncio.wait(
            waiting, timeout=SESSION_WAIT_S, return_when=asyncio.FIRST_COMPLETED
        )
        if not (session_future.done() or vt_future.done()) and off_flow_future in done:
            # A transient hop is tolerated: give the page a moment to ask for appointments.
            await asyncio.wait(
                {session_future, vt_future},
                timeout=OFF_FLOW_GRACE_S,
                return_when=asyncio.FIRST_COMPLETED,
            )
        if session_future.done():
            return await self._capture(session_future.result())
        if vt_future.done():
            return await self._capture_visit_types(vt_future.result())
        if is_login_url(page.url):
            raise SessionExpired
        if off_flow_future.done():
            raise self._off_flow_error(off_flow_future.result())
        await self._finish_trace(page, trace)
        raise ProviderError(
            f"portal page did not request appointment data ({trace.short_summary()})"
        )

    @staticmethod
    def _off_flow_error(url: str) -> UnsupportedFlowError:
        return UnsupportedFlowError(
            f"portal routed this provider type to another flow: {masked_path(url)}"
        )

    async def _capture(self, response: Any) -> SessionCapture:
        status = response.status
        if status == 401:
            raise SessionExpired
        try:
            payload = await response.json()
        except Exception:  # noqa: BLE001 - browser errors are mapped to ProviderError
            raise ProviderBlockedError(f"session response is not JSON (HTTP {status})") from None
        request = response.request
        try:
            authentication = json.loads(request.post_data or "")["authentication"]
        except (ValueError, KeyError, TypeError):
            raise ProviderError("session request has no authentication field") from None
        if not isinstance(authentication, str) or not authentication:
            raise ProviderError("session request has no authentication field")
        raw = await request.all_headers()
        headers = {k: v for k, v in raw.items() if k.lower() not in _DROP_HEADERS and ":" not in k}
        if status >= 400:
            raise ProviderError(f"session request failed (HTTP {status})")
        return SessionCapture(
            session_url=response.url,
            status=status,
            payload=payload,
            authentication=authentication,
            headers=headers,
        )

    async def _capture_visit_types(self, response: Any) -> VisitTypesCapture:
        status = response.status
        if status == 401:
            raise SessionExpired
        try:
            payload = await response.json()
        except Exception:  # noqa: BLE001 - browser errors are mapped to ProviderError
            raise ProviderBlockedError(
                f"visit types response is not JSON (HTTP {status})"
            ) from None
        request = response.request
        try:
            body = json.loads(request.post_data or "")
        except (ValueError, TypeError):
            raise ProviderError("visit_types request has no JSON body") from None
        if not isinstance(body, dict):
            raise ProviderError("visit_types request has no JSON body")
        raw = await request.all_headers()
        headers = {k: v for k, v in raw.items() if k.lower() not in _DROP_HEADERS and ":" not in k}
        if status >= 400:
            raise ProviderError(f"visit types request failed (HTTP {status})")
        return VisitTypesCapture(
            url=response.url, status=status, payload=payload, request_body=body, headers=headers
        )

    async def _page_post(self, url: str, headers: Mapping[str, str], body: str) -> PortalResponse:
        """The only in-page request helper. Denylist and allow-list are checked first."""
        check_request_allowed("POST", url)
        if self._page is None or self._page.is_closed():
            raise ProviderError("no open portal page for the request")
        self.last_post = {"status": None, "kind": "error"}
        try:
            result = await self._page.evaluate(
                _PAGE_POST_JS, {"url": url, "headers": dict(headers), "body": body}
            )
        except Exception as exc:  # noqa: BLE001 - browser errors are mapped to ProviderError
            raise ProviderError(f"in-page request failed: {type(exc).__name__}") from None
        status = int(result.get("status", 0))
        text = result.get("text") or ""
        self.last_post = {"status": status, "kind": "json"}
        try:
            payload = json.loads(text)
        except ValueError:
            html = "html" in text[:200].lower()
            self.last_post["kind"] = "html" if html else "other"
            raise ProviderBlockedError(f"in-page response is not JSON (HTTP {status})") from None
        if status >= 400:
            raise ProviderError(f"in-page request failed (HTTP {status})")
        return PortalResponse(status=status, payload=payload)

    async def post_dialog(self, call: DialogCall) -> PortalResponse:
        if not isinstance(call, DialogCall):  # only validated requests may be sent
            raise DialogGuardError("odoro/dialog refused: not a validated DialogCall")
        return await self._page_post(call.url, call.headers, call.body)

    async def post_appointments(self, call: AppointmentsCall) -> PortalResponse:
        if not isinstance(call, AppointmentsCall):
            raise AppointmentsGuardError("provider_appointments refused: not a validated call")
        return await self._page_post(call.url, call.headers, call.body)

    async def dom_facts(self) -> dict[str, Any]:
        """Structure-only facts about the PickType screen (for the probe)."""
        page = self._page
        if page is None or page.is_closed():
            return {}
        with contextlib.suppress(Exception):
            await page.wait_for_selector("[role=radio], button[class*=continueBtn]", timeout=5000)
        try:
            return dict(await page.evaluate(_DOM_FACTS_JS))
        except Exception as exc:  # noqa: BLE001 - diagnostics must not fail the probe
            return {"error_class": type(exc).__name__}

    async def release(self) -> None:
        page, self._page = self._page, None
        if page is not None:
            with contextlib.suppress(Exception):
                await page.close()

    async def logout(self) -> int:
        """Visit the portal's logout URL. Returns the HTTP status (0 if unknown)."""
        page = await self._context.new_page()
        try:
            resp = await page.goto(LOGOUT_URL, wait_until="domcontentloaded")
            return resp.status if resp is not None else 0
        finally:
            with contextlib.suppress(Exception):
                await page.close()

    async def close(self) -> None:
        await self.release()
        with contextlib.suppress(Exception):
            await self._context.close()
