"""Tests for the member-portal provider. No browser, no network: the browser layer is faked."""

import asyncio
import json
import logging
import re
import sys
from datetime import datetime
from pathlib import Path

import pytest

from tor_finder.contracts import (
    Offer,
    ProviderAuthError,
    ProviderBlockedError,
    ProviderError,
    SlotDetailProvider,
    VisitType,
)
from tor_finder.providers import member
from tor_finder.providers.member import (
    AppointmentsCall,
    AppointmentsGuardError,
    Credentials,
    DialogCall,
    DialogGuardError,
    MemberSlotProvider,
    PortalResponse,
    RequestDeniedError,
    SessionBook,
    SessionCapture,
    SessionExpired,
    VisitTypesCapture,
    build_appointments_call,
    build_dialog_call,
    build_router_url,
    load_credentials,
    months_to_fetch,
    parse_dialog_response,
    parse_session_response,
)

SECRET_PW = "Zx9-very-secret-pw"  # gitleaks:allow (fake test password)
SECRET_ID = "123456782"
REFS = {"object_id": "111", "employee_id": "222", "object_type": "S", "summons_type": "3"}
SESSION_URL = "https://online.maccabi4u.co.il/sonline/AppointmentOrderAPI/v1/x/odoro/session"
NOW = datetime(2027, 1, 10, 9, 0)


# ---------------------------------------------------------------------------- builders


def day(date, *times):
    return {"dayDate": date, "times": {"time": list(times)}}


def session_payload(days, view="202701", first="202701", last="202702", **extra):
    return {
        "result": "00",
        "session_id": "sid-1",
        "message": ["ok"],
        "request": {
            "@type": "appoint",
            "appoint": {
                "months": {"view_month": view, "first_month": first, "last_month": last},
                "days": {"day": days},
            },
        },
        "error_Message": "",
        **extra,
    }


def dialog_payload(days):
    return {"result": "00", "request": {"appoint": {"days": {"day": days}}}}


def make_capture(payload=None):
    return SessionCapture(
        session_url=SESSION_URL,
        status=200,
        payload=payload or session_payload([day("20270112", "0830")]),
        authentication="auth-const",
        headers={"authorization": "Bearer t", "uzlc": "z"},
    )


def make_offer(visit=VisitType.CLINIC, refs=REFS, slots=(datetime(2027, 1, 12, 8, 30),)):
    return Offer(
        doctor_id="222-111",
        doctor_name="Dr X",
        city_code="5000",
        city_name="C",
        address="A",
        visit_type=visit,
        slots=slots,
        booking_url=None,
        source="public",
        refs=refs,
    )


class FakeSession:
    def __init__(self, factory, *, login_error=None):
        self.factory = factory
        self.login_error = login_error
        self.logged_in = False
        self.closed = False
        self.released = 0
        self.fetches = 0
        self.dialogs: list[DialogCall] = []
        self.appointment_calls: list[AppointmentsCall] = []

    async def login(self, credentials):
        assert isinstance(credentials, Credentials)
        self.factory.logins += 1
        if self.login_error:
            raise self.login_error
        self.logged_in = True

    async def fetch_session(self, router_url):
        self.fetches += 1
        self.factory.router_urls.append(router_url)
        await self.factory.on_fetch()
        step = self.factory.fetch_script.pop(0) if self.factory.fetch_script else None
        if isinstance(step, Exception) or (isinstance(step, type) and issubclass(step, Exception)):
            raise step
        return step or self.factory.capture

    async def post_dialog(self, call):
        assert isinstance(call, DialogCall)
        self.dialogs.append(call)
        outcome = self.factory.dialogs.get(call.response)
        if isinstance(outcome, list):
            outcome = outcome.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return PortalResponse(200, outcome)

    async def post_appointments(self, call):
        assert isinstance(call, AppointmentsCall)
        self.appointment_calls.append(call)
        outcome = self.factory.appointments.get(call.query_month)
        if isinstance(outcome, Exception):
            raise outcome
        return PortalResponse(200, outcome)

    async def release(self):
        self.released += 1

    async def close(self):
        self.closed = True


class FakeFactory:
    def __init__(self):
        self.sessions: list[FakeSession] = []
        self.logins = 0
        self.login_errors: list[Exception | None] = []
        self.router_urls: list[str] = []
        self.fetch_script: list = []
        self.capture = make_capture()
        self.dialogs: dict = {}
        self.appointments: dict = {}
        self.closed = False
        self.concurrent = 0
        self.max_concurrent = 0
        self.gate: asyncio.Event | None = None

    async def new_session(self):
        err = self.login_errors.pop(0) if self.login_errors else None
        s = FakeSession(self, login_error=err)
        self.sessions.append(s)
        return s

    async def on_fetch(self):
        self.concurrent += 1
        self.max_concurrent = max(self.max_concurrent, self.concurrent)
        try:
            if self.gate is not None:
                await self.gate.wait()
            else:
                await asyncio.sleep(0)
        finally:
            self.concurrent -= 1

    async def aclose(self):
        self.closed = True


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def secrets(tmp_path):
    (tmp_path / "owner").write_text(f"{SECRET_ID}\n{SECRET_PW}\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def fac():
    return FakeFactory()


async def _nosleep(_):
    return None


@pytest.fixture
async def provider(secrets, fac, clock):
    p = MemberSlotProvider(
        secrets,
        factory=fac,
        clock=clock,
        sleep=_nosleep,
        now=lambda: NOW,
        month_delay=0.5,
        start_reaper=False,
    )
    yield p
    await p.aclose()


# ---------------------------------------------------------------------------- month guard

BAD_MONTHS = [
    "202701151030",  # twelve digits: this is the booking form
    "20270115",
    "abcdef",
    "2027-01",
    "",
    " 202701",
    "202701 ",
    "202701\n",
    "\t202701",
    "２０２７０１",  # full-width digits
    "202713",
    "202700",
    None,
    202701,
    b"202701",
]


@pytest.mark.parametrize("bad", BAD_MONTHS)
def test_guard_refuses_before_building_anything(bad):
    with pytest.raises(DialogGuardError):
        build_dialog_call(make_capture(), bad)


@pytest.mark.parametrize("bad", ["202701151030", "20270115", "abcdef", "", " 202701"])
def test_dialog_call_refuses_direct_construction(bad):
    with pytest.raises(DialogGuardError):
        DialogCall(
            url="https://h/x/odoro/dialog",
            headers={},
            session_id="s",
            authentication="a",
            month=bad,
        )


def test_guard_error_is_not_a_provider_error():
    # Must never be swallowed by the "return partial results" handling.
    assert not issubclass(DialogGuardError, ProviderError)


def test_valid_month_builds_dialog_request():
    call = build_dialog_call(make_capture(), "202702")
    assert (
        call.url == "https://online.maccabi4u.co.il/sonline/AppointmentOrderAPI/v1/x/odoro/dialog"
    )
    assert json.loads(call.body) == {
        "session_id": "sid-1",
        "authentication": "auth-const",
        "response": "202702",
    }
    assert call.headers["uzlc"] == "z"
    assert "auth-const" not in repr(call) and "sid-1" not in repr(call)


def test_dialog_requests_have_exactly_one_construction_site():
    src = Path(member.__file__).read_text(encoding="utf-8")
    assert len(re.findall(r"\bDialogCall\(", src)) == 2  # month builder + options builder
    assert len(re.findall(r"\bbuild_dialog_call\(", src)) == 2  # definition + provider use
    assert len(re.findall(r"\bbuild_option_call\(", src)) == 2  # definition + one use
    assert len(re.findall(r"\bAppointmentsCall\(", src)) == 1  # inside build_appointments_call
    assert len(re.findall(r"\bbuild_appointments_call\(", src)) == 3  # def + two provider uses
    assert len(re.findall(r"\.evaluate\(\s*_PAGE_POST_JS", src)) == 1  # one in-page helper


async def test_playwright_session_refuses_unvalidated_dialog():
    sess = member.PlaywrightSession(context=None)
    with pytest.raises(DialogGuardError):
        await sess.post_dialog({"response": "202701151030"})  # type: ignore[arg-type]


# ---------------------------------------------------------------------------- month range


def test_months_across_year_boundary():
    assert months_to_fetch("202611", "202611", "202702", 10) == ["202612", "202701", "202702"]


def test_months_cap_counts_the_first_month():
    assert months_to_fetch("202611", "202611", "202702", 3) == ["202612", "202701"]
    assert months_to_fetch("202611", "202611", "202702", 2) == ["202612"]
    assert months_to_fetch("202611", "202611", "202702", 1) == []
    assert months_to_fetch("202611", "202611", "202702", 0) == []


def test_months_single_month_range():
    assert months_to_fetch("202701", "202701", "202701", 3) == []


def test_months_view_not_first_and_reversed_range():
    assert months_to_fetch("202702", "202701", "202703", 5) == ["202701", "202703"]
    assert months_to_fetch("202703", "202703", "202701", 5) == []


def test_months_reject_bad_input():
    with pytest.raises(DialogGuardError):
        months_to_fetch("2027-01", "202701", "202702", 3)


# ---------------------------------------------------------------------------- parsing


def test_parse_session_basic():
    data = parse_session_response(
        session_payload([day("20270113", "1000", "0830"), day("20270112", "0830")])
    )
    assert (data.view_month, data.first_month, data.last_month) == ("202701", "202701", "202702")
    assert data.slots == [
        datetime(2027, 1, 12, 8, 30),
        datetime(2027, 1, 13, 8, 30),
        datetime(2027, 1, 13, 10, 0),
    ]


def test_parse_single_object_quirks():
    payload = session_payload({"dayDate": "20270112", "times": {"time": "0830"}})
    assert parse_session_response(payload).slots == [datetime(2027, 1, 12, 8, 30)]
    payload = session_payload([{"dayDate": "20270112", "times": {"time": ["0830"]}}])
    assert parse_session_response(payload).slots == [datetime(2027, 1, 12, 8, 30)]


def test_parse_dedupes_and_pads_numeric_times():
    payload = session_payload([day("20270112", "0830", "0830", 900)])
    assert parse_session_response(payload).slots == [
        datetime(2027, 1, 12, 8, 30),
        datetime(2027, 1, 12, 9, 0),
    ]


@pytest.mark.parametrize(
    "days",
    [[], "", None, {}, {"day": []}],
)
def test_parse_empty_month(days):
    payload = session_payload([])
    payload["request"]["appoint"]["days"] = days
    assert parse_session_response(payload).slots == []
    dialog = {"result": "00", "request": {"appoint": {"days": days}}}
    assert parse_dialog_response(dialog) == []


def test_parse_day_without_times_is_empty():
    payload = session_payload([{"dayDate": "20270112", "times": ""}])
    assert parse_session_response(payload).slots == []


def test_parse_dialog_shape_variants():
    days = [day("20270205", "1530")]
    expect = [datetime(2027, 2, 5, 15, 30)]
    assert parse_dialog_response(dialog_payload(days)) == expect
    assert parse_dialog_response({"appoint": {"days": {"day": days}}}) == expect
    assert parse_dialog_response({"response": {"days": {"day": days}}}) == expect


@pytest.mark.parametrize(
    "payload",
    [
        "html",
        [],
        None,
        {"result": "00"},
        {"result": "00", "request": {"options": None}},
        session_payload([{"dayDate": "2027-01-12", "times": {"time": ["0830"]}}]),
        session_payload([{"dayDate": "20270112", "times": {"time": ["8:30"]}}]),
        session_payload(["20270112"]),
        session_payload([day("20270132", "0830")]),
        session_payload([day("20270112", "2561")]),
    ],
)
def test_parse_malformed_raises_provider_error(payload):
    with pytest.raises(ProviderError):
        parse_session_response(payload)


def test_parse_session_requires_id_and_months():
    bad = session_payload([])
    del bad["session_id"]
    with pytest.raises(ProviderError):
        parse_session_response(bad)
    bad = session_payload([], view="2027-01")
    with pytest.raises(ProviderError):
        parse_session_response(bad)


def test_non_zero_result_is_an_error():
    with pytest.raises(ProviderError, match="result code"):
        parse_session_response(session_payload([], result="07"))
    with pytest.raises(ProviderError, match="result code"):
        parse_dialog_response({"result": "07"})


def test_malformed_error_text_has_key_names_only():
    payload = {"result": "00", "weird": {"patientName": "Zed Secretson", "n": 5}}
    with pytest.raises(ProviderError) as ei:
        parse_dialog_response(payload)
    text = str(ei.value)
    assert "patientName" in text and "weird" in text
    assert "Zed Secretson" not in text


# ---------------------------------------------------------------------------- credentials


def test_load_credentials_ok(secrets):
    creds = load_credentials(secrets, "owner")
    assert (creds.id_number, creds.password) == (SECRET_ID, SECRET_PW)


def test_credentials_never_in_repr():
    creds = Credentials(SECRET_ID, SECRET_PW)
    for text in (repr(creds), str(creds), f"{creds}", repr([creds])):
        assert SECRET_PW not in text and SECRET_ID not in text


def test_credentials_missing_file(tmp_path):
    with pytest.raises(ProviderAuthError, match="nope"):
        load_credentials(tmp_path, "nope")


@pytest.mark.parametrize(
    "content",
    [
        "",
        f"{SECRET_ID}\n",
        f"{SECRET_ID}",
        f"{SECRET_ID}\n\n",
        f"{SECRET_ID}\n   \n",
        f"not-an-id\n{SECRET_PW}\n",
        f"\n{SECRET_PW}\n",
        f"{SECRET_ID}0000\n{SECRET_PW}\n",
    ],
)
def test_credentials_malformed_names_ref_not_content(tmp_path, content):
    (tmp_path / "bad").write_text(content, encoding="utf-8")
    with pytest.raises(ProviderAuthError) as ei:
        load_credentials(tmp_path, "bad")
    text = str(ei.value)
    assert "bad" in text
    assert SECRET_PW not in text and SECRET_ID not in text and "not-an-id" not in text


def test_credentials_binary_garbage(tmp_path):
    (tmp_path / "bin").write_bytes(b"\xff\xfe\x00garbage")
    with pytest.raises(ProviderAuthError):
        load_credentials(tmp_path, "bin")


@pytest.mark.parametrize(
    "ref", ["../owner", "a/b", "/etc/passwd", "..", "a\\b", "", "x..y", "a\x00"]
)
def test_credentials_ref_path_traversal(secrets, ref):
    with pytest.raises(ProviderAuthError):
        load_credentials(secrets, ref)


def test_secrets_dir_from_env(monkeypatch):
    monkeypatch.setenv(member.SECRETS_DIR_ENV, "/somewhere")
    assert member.secrets_dir_from_env() == Path("/somewhere")
    monkeypatch.delenv(member.SECRETS_DIR_ENV)
    assert member.secrets_dir_from_env() == Path("/run/secrets")


# ---------------------------------------------------------------------------- session book


def test_book_min_interval_with_injected_clock():
    clock = Clock()
    book = SessionBook(min_login_interval=600, clock=clock)
    book.check_login_allowed("a")
    book.record_login_attempt("a")
    clock.t += 599
    with pytest.raises(ProviderError) as ei:
        book.check_login_allowed("a")
    assert not isinstance(ei.value, ProviderAuthError)
    book.check_login_allowed("b")  # independent per reference
    clock.t += 1
    book.check_login_allowed("a")


def test_book_lockout_and_reset():
    clock = Clock()
    book = SessionBook(min_login_interval=600, clock=clock)
    book.record_login_attempt("a")
    book.record_auth_failure("a")
    clock.t += 10_000
    with pytest.raises(ProviderAuthError):
        book.check_login_allowed("a")
    book.check_login_allowed("b")
    book.reset("a")
    book.check_login_allowed("a")  # reset also clears the interval


def test_book_idle_tracking():
    clock = Clock()
    book = SessionBook(idle_timeout=300, clock=clock)
    book.touch("a")
    clock.t += 299
    assert book.idle_refs() == []
    clock.t += 1
    assert book.idle_refs() == ["a"]
    book.forget("a")
    assert book.idle_refs() == []


# ---------------------------------------------------------------------------- router URL


def test_router_url_has_observed_parameters():
    url = build_router_url(REFS, NOW)
    assert url.startswith(
        "https://online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointmentRouter?"
    )
    for part in (
        "object_id=111",
        "summon_type=3",
        "object_type=S",
        "employee_id=222",
        "relative=-1",
        "action_type=1",
        "source=1",
        "begin_date=2027-01-10T09%3A00%3A00",
        "shaban=false",
    ):
        assert part in url


def test_router_url_requires_refs_and_tolerates_missing_summons():
    with pytest.raises(ProviderError):
        build_router_url({"object_id": "1"}, NOW)
    refs = {k: v for k, v in REFS.items() if k != "summons_type"}
    assert "summon_type" not in build_router_url(refs, NOW)


def test_login_url_detection():
    assert member.is_login_url("https://mac.maccabi4u.co.il/login?SAMLRequest=x")
    assert member.is_login_url("https://online.maccabi4u.co.il/my.policy")
    assert not member.is_login_url("https://online.maccabi4u.co.il/sonline/homepage/x")
    assert member.is_landing_url("https://online.maccabi4u.co.il/sonline/homepage/x")
    assert not member.is_landing_url("https://mac.maccabi4u.co.il/login")
    assert member.login_needs_more_input("https://mac.maccabi4u.co.il/login?x=1#/otp")
    assert not member.login_needs_more_input("https://mac.maccabi4u.co.il/login?x=1#/loginPassword")


# ---------------------------------------------------------------------------- provider


def test_provider_satisfies_protocol(secrets, fac):
    p = MemberSlotProvider(secrets, factory=fac, start_reaper=False)
    assert isinstance(p, SlotDetailProvider)
    assert MemberSlotProvider.name == "member"
    assert SECRET_PW not in repr(p)


async def test_remote_odoro_offer_with_direct_calendar_returns_own_slots(provider, fac):
    offer = make_offer(VisitType.REMOTE, refs={**REFS, "summons_type": "8"})
    assert await provider.fetch_slots("owner", offer) == offer.slots
    assert fac.logins == 1 and fac.sessions[0].dialogs == []  # the portal is opened now


async def test_missing_refs_is_provider_error(provider, fac):
    with pytest.raises(ProviderError):
        await provider.fetch_slots("owner", make_offer(refs={}))
    assert fac.logins == 0


async def test_bad_reference_rejected_before_anything(provider, fac):
    with pytest.raises(ProviderAuthError):
        await provider.fetch_slots("../owner", make_offer())
    assert fac.logins == 0


async def test_happy_path_collects_and_dedupes_months(provider, fac, caplog):
    fac.capture = make_capture(
        session_payload([day("20270113", "1000"), day("20270112", "0830")], last="202703")
    )
    fac.dialogs = {
        "202702": dialog_payload([day("20270203", "0900"), day("20270113", "1000")]),
        "202703": dialog_payload({"dayDate": "20270301", "times": {"time": "1100"}}),
    }
    slots = await provider.fetch_slots("owner", make_offer())
    assert slots == (
        datetime(2027, 1, 12, 8, 30),
        datetime(2027, 1, 13, 10, 0),
        datetime(2027, 2, 3, 9, 0),
        datetime(2027, 3, 1, 11, 0),
    )
    session = fac.sessions[0]
    assert [c.month for c in session.dialogs] == ["202702", "202703"]
    assert all(re.fullmatch(r"[0-9]{6}", c.response) for c in session.dialogs)
    assert session.released == 1
    assert SECRET_PW not in caplog.text and SECRET_ID not in caplog.text


async def test_month_cap_limits_dialog_calls(secrets, fac, clock):
    fac.capture = make_capture(session_payload([day("20270112", "0830")], last="202712"))
    p = MemberSlotProvider(
        secrets, factory=fac, clock=clock, sleep=_nosleep, now=lambda: NOW,
        max_months=2, start_reaper=False,
    )  # fmt: skip
    fac.dialogs = {"202702": dialog_payload([day("20270203", "0900")])}
    slots = await p.fetch_slots("owner", make_offer())
    assert [c.month for c in fac.sessions[0].dialogs] == ["202702"]
    assert len(slots) == 2
    await p.aclose()


async def test_delay_between_dialog_calls(secrets, fac, clock):
    delays = []

    async def sleep(s):
        delays.append(s)

    fac.capture = make_capture(session_payload([day("20270112", "0830")], last="202703"))
    fac.dialogs = {"202702": dialog_payload([]), "202703": dialog_payload([])}
    p = MemberSlotProvider(
        secrets, factory=fac, clock=clock, sleep=sleep, now=lambda: NOW,
        month_delay=0.7, max_months=5, start_reaper=False,
    )  # fmt: skip
    await p.fetch_slots("owner", make_offer())
    assert delays == [0.7, 0.7]
    await p.aclose()


@pytest.mark.parametrize(
    "failure", [ProviderError("boom"), ProviderBlockedError("html"), "malformed"]
)
async def test_later_month_failure_returns_partial(provider, fac, caplog, failure):
    fac.capture = make_capture(
        session_payload([day("20270112", "0830")], last="202704"),
    )
    fac.dialogs = {
        "202702": dialog_payload([day("20270203", "0900")]),
        "202703": {"unexpected": {"patient": "Zed Secretson"}}
        if failure == "malformed"
        else failure,
        "202704": dialog_payload([day("20270401", "0900")]),
    }
    provider._max_months = 4
    with caplog.at_level(logging.WARNING):
        slots = await provider.fetch_slots("owner", make_offer())
    assert slots == (datetime(2027, 1, 12, 8, 30), datetime(2027, 2, 3, 9, 0))
    assert [c.month for c in fac.sessions[0].dialogs] == ["202702", "202703"]  # stopped there
    assert "202703" in caplog.text
    assert "Zed Secretson" not in caplog.text and "boom" not in caplog.text


async def test_malformed_session_response_is_provider_error(provider, fac):
    fac.capture = make_capture({"result": "00", "session_id": "s"})
    with pytest.raises(ProviderError):
        await provider.fetch_slots("owner", make_offer())


async def test_session_is_reused(provider, fac):
    await provider.fetch_slots("owner", make_offer())
    await provider.fetch_slots("owner", make_offer())
    assert fac.logins == 1 and len(fac.sessions) == 1
    assert fac.sessions[0].fetches == 2


async def test_credentials_are_loaded_only_when_logging_in(provider, fac, secrets):
    await provider.fetch_slots("owner", make_offer())
    (secrets / "owner").unlink()
    await provider.fetch_slots("owner", make_offer())  # reused session needs no file
    assert fac.logins == 1


async def test_expired_session_relogs_in_once_after_interval(provider, fac, clock):
    await provider.fetch_slots("owner", make_offer())
    fac.fetch_script = [SessionExpired]
    clock.t += 601
    slots = await provider.fetch_slots("owner", make_offer())
    assert slots
    assert fac.logins == 2 and len(fac.sessions) == 2
    assert fac.sessions[0].closed is True


async def test_expired_session_within_min_interval_is_refused(provider, fac, clock):
    await provider.fetch_slots("owner", make_offer())
    fac.fetch_script = [SessionExpired]
    clock.t += 60
    with pytest.raises(ProviderError) as ei:
        await provider.fetch_slots("owner", make_offer())
    assert not isinstance(ei.value, ProviderAuthError)
    assert fac.logins == 1


async def test_expired_right_after_login_does_not_loop(provider, fac):
    fac.fetch_script = [SessionExpired, SessionExpired, SessionExpired]
    with pytest.raises(ProviderError, match="expired"):
        await provider.fetch_slots("owner", make_offer())
    assert fac.logins == 1
    assert fac.sessions[0].closed is True


async def test_auth_failure_locks_out_until_reset(provider, fac, clock):
    fac.login_errors = [ProviderAuthError("login rejected by the portal")]
    with pytest.raises(ProviderAuthError):
        await provider.fetch_slots("owner", make_offer())
    assert fac.logins == 1 and fac.sessions[0].closed is True

    clock.t += 10_000
    with pytest.raises(ProviderAuthError, match="locked"):
        await provider.fetch_slots("owner", make_offer())
    assert fac.logins == 1 and len(fac.sessions) == 1  # no second attempt at all

    provider.reset("owner")
    assert await provider.fetch_slots("owner", make_offer())
    assert fac.logins == 2


async def test_lockout_is_per_reference(provider, fac, secrets):
    (secrets / "other").write_text(f"{SECRET_ID}\n{SECRET_PW}\n", encoding="utf-8")
    fac.login_errors = [ProviderAuthError("rejected")]
    with pytest.raises(ProviderAuthError):
        await provider.fetch_slots("owner", make_offer())
    assert await provider.fetch_slots("other", make_offer())


async def test_missing_credentials_file_does_not_lock_out(provider, fac, secrets):
    (secrets / "late").mkdir(exist_ok=True)
    with pytest.raises(ProviderAuthError, match="late"):
        await provider.fetch_slots("late", make_offer())
    assert fac.logins == 0
    (secrets / "late").rmdir()
    (secrets / "late").write_text(f"{SECRET_ID}\n{SECRET_PW}\n", encoding="utf-8")
    assert await provider.fetch_slots("late", make_offer())


async def test_unexpected_login_error_closes_session_without_lockout(provider, fac, clock):
    fac.login_errors = [ProviderBlockedError("challenge")]
    with pytest.raises(ProviderBlockedError):
        await provider.fetch_slots("owner", make_offer())
    assert fac.sessions[0].closed is True
    assert not provider._book.is_locked("owner")
    with pytest.raises(ProviderError, match="rate-limited"):  # still counts as an attempt
        await provider.fetch_slots("owner", make_offer())
    clock.t += 601
    assert await provider.fetch_slots("owner", make_offer())


async def test_calls_for_one_reference_are_serialised(provider, fac):
    fac.gate = asyncio.Event()
    t1 = asyncio.create_task(provider.fetch_slots("owner", make_offer()))
    t2 = asyncio.create_task(provider.fetch_slots("owner", make_offer()))
    for _ in range(10):
        await asyncio.sleep(0)
    assert fac.max_concurrent == 1
    fac.gate.set()
    await asyncio.gather(t1, t2)
    assert fac.max_concurrent == 1 and fac.logins == 1


async def test_idle_contexts_are_closed_and_reopened(secrets, fac, clock):
    p = MemberSlotProvider(
        secrets, factory=fac, clock=clock, sleep=_nosleep, now=lambda: NOW,
        idle_timeout=300, min_login_interval=0, start_reaper=False,
    )  # fmt: skip
    await p.fetch_slots("owner", make_offer())
    clock.t += 299
    await p.close_idle()
    assert fac.sessions[0].closed is False
    clock.t += 2
    await p.close_idle()
    assert fac.sessions[0].closed is True
    await p.fetch_slots("owner", make_offer())
    assert fac.logins == 2
    await p.aclose()


async def test_idle_reaper_task_runs_and_stops(secrets, fac):
    p = MemberSlotProvider(
        secrets, factory=fac, sleep=_nosleep, now=lambda: NOW, idle_timeout=0.01,
        min_login_interval=0,
    )  # fmt: skip
    p._book.idle_timeout = 0.0  # reaper interval has a 1 s floor; close at the first tick
    await p.fetch_slots("owner", make_offer())
    assert p._reaper is not None
    await p.aclose()
    assert p._reaper is None


async def test_aclose_closes_sessions_and_factory(provider, fac):
    await provider.fetch_slots("owner", make_offer())
    await provider.aclose()
    assert fac.sessions[0].closed and fac.closed


def test_missing_playwright_gives_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright", None)
    with pytest.raises(ProviderError, match="install"):
        member._import_playwright()


# ---------------------------------------------------------------------------- trace masking

SECRET_QUERY = "https://online.maccabi4u.co.il/sonline/AppointmentOrderAPI/v1/members/0/123456789/x?token=SECRETTOKEN&id=987654321"


def test_mask_helpers():
    assert member.mask_digits("a/12/b/123456789/v1") == "a/#/b/#/v1"
    assert member.masked_path(SECRET_QUERY) == (
        "online.maccabi4u.co.il/sonline/AppointmentOrderAPI/v1/members/0/#/x"
    )
    assert member.masked_path("https://visit.maccabi4u.co.il/visit/Order/555") == (
        "visit.maccabi4u.co.il/visit/Order/#"
    )
    assert member.masked_path("https://evil.example/999999/p") == "other-host/#/p"
    assert member.masked_path("https://evilmaccabi4u.co.il/p") == "other-host/p"
    text = member.scrub_message("failed GET https://h/x?token=SECRETTOKEN 123456789 ok")
    assert "SECRETTOKEN" not in text and "123456789" not in text and "?..." in text


def test_mask_router_url_keeps_only_structural_values():
    url = build_router_url(REFS, NOW)
    masked = member.mask_router_url(url)
    assert masked.startswith(
        "online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointmentRouter?"
    )
    for kept in ("summon_type=3", "object_type=S", "action_type=1", "source=1", "relative=-1"):
        assert kept in masked
    for hidden in ("111", "222", "2027", "serguide", "false"):
        assert hidden not in masked
    assert "object_id=*" in masked and "employee_id=*" in masked and "begin_date=*" in masked


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("about:blank", "ignore"),
        (
            "https://online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointmentRouter?x=1",
            "flow",
        ),
        (
            "https://online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointment/PickType//",
            "flow",
        ),
        (
            "https://online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointment/PickType/PickTime/",
            "flow",
        ),
        ("https://online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointment/Odoro/", "flow"),
        (
            "https://online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointment/Gynecology/CPT/",
            "off_flow",
        ),
        (
            "https://online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointment/Confirm/",
            "off_flow",
        ),
        ("https://mac.maccabi4u.co.il/login?SAMLRequest=x", "login"),
        ("https://online.maccabi4u.co.il/my.policy", "login"),
        ("https://visit.maccabi4u.co.il/visit/AppointmentsOrder/1", "off_flow"),
        ("https://online.maccabi4u.co.il/sonline/homepage/x", "off_flow"),
        ("https://online.maccabi4u.co.il/serguide/", "off_flow"),
    ],
)
def test_classify_navigation(url, kind):
    assert member.classify_navigation(url) == kind


def _xhr(
    trace, path, status=200, host="online.maccabi4u.co.il", ctype="application/json", rt="xhr"
):
    trace.on_response(
        method="POST", url=f"https://{host}{path}?q=SECRET", status=status,
        content_type=ctype, resource_type=rt,
    )  # fmt: skip


def test_trace_filters_masks_and_has_no_query():
    t = member.PortalTrace()
    t.set_router(build_router_url(REFS, NOW))
    assert (t.summons_type, t.object_type) == ("3", "S")
    _xhr(t, "/sonline/MainAppAPI/v1/members/0/123456789/providers")
    _xhr(t, "/sonline/x/members/0/123456789/log/centralized")  # logging: excluded
    _xhr(t, "/sonline/MainAppAPI/v1/members/0/123456789/ibm/log")
    _xhr(t, "/serguide/webapi/api/ClientLog/WriteCentrilizedLog/")
    _xhr(t, "/c99a4269-161c-4242-a3f0-28d44fa6ce24")  # Radware beacon
    _xhr(t, "/assets/app.js")
    _xhr(t, "/sonline/img.png")
    _xhr(t, "/sonline/doc", rt="document")  # not XHR/fetch
    _xhr(t, "/api/x", host="www.google.com")  # not a Maccabi host
    _xhr(t, "/api/x", host="evilmaccabi4u.co.il")
    _xhr(
        t,
        "/visit/api/orders/55",
        host="visit.maccabi4u.co.il",
        status=500,
        ctype="text/html",
        rt="fetch",
    )
    snap = t.snapshot()
    assert snap["requests"] == [
        {"method": "POST", "host": "online.maccabi4u.co.il",
         "path": "/sonline/MainAppAPI/v1/members/0/#/providers", "status": 200},
        {"method": "POST", "host": "visit.maccabi4u.co.il",
         "path": "/visit/api/orders/#", "status": 500},
    ]  # fmt: skip
    assert snap["html_where_json"] is True
    dumped = json.dumps(snap)
    assert "SECRET" not in dumped and "123456789" not in dumped and "55" not in dumped


def test_trace_caps_requests_and_counts_dropped():
    t = member.PortalTrace()
    for i in range(member.TRACE_MAX_REQUESTS + 25):
        _xhr(t, f"/sonline/api/call{i % 3}")
    snap = t.snapshot()
    assert len(snap["requests"]) == 80 == member.TRACE_MAX_REQUESTS
    assert snap["requests_dropped"] == 25
    assert snap["html_where_json"] is False


def test_trace_navigations_dedupe_cap_and_mask():
    t = member.PortalTrace()
    t.on_navigation("about:blank")
    t.on_navigation("https://online.maccabi4u.co.il/sonline/appointmentOrder/R?a=1")
    t.on_navigation("https://online.maccabi4u.co.il/sonline/appointmentOrder/R?a=2")  # same path
    t.on_navigation("https://visit.maccabi4u.co.il/visit/AppointmentsOrder/123456")
    assert t.snapshot()["navigations"] == [
        "online.maccabi4u.co.il/sonline/appointmentOrder/R",
        "visit.maccabi4u.co.il/visit/AppointmentsOrder/#",
    ]
    for i in range(100):
        t.on_navigation(f"https://online.maccabi4u.co.il/p{chr(97 + i % 26)}{chr(97 + i // 26)}")
    assert len(t.navigations) == member.TRACE_MAX_NAVIGATIONS


def test_trace_odoro_structure_and_finish_masking():
    t = member.PortalTrace()
    t.on_odoro(SECRET_QUERY.replace("/x?", "/odoro/session?"), 200, {"result": "00", "who": "Zed"})
    t.on_odoro("https://online.maccabi4u.co.il/a/odoro/dialog", 200, member._NOT_JSON)
    t.finish("https://online.maccabi4u.co.il/sonline/p/123456?x=1", "Title 20270112 Zed", True)
    snap = t.snapshot()
    assert snap["odoro"][0]["structure"] == "{result:str,who:str}"
    assert snap["odoro"][1]["structure"] == "not-json"
    assert snap["final"] == "online.maccabi4u.co.il/sonline/p/#"
    assert snap["title"] == "Title # Zed" and snap["block_suspected"] is True
    assert 'Zed"' not in json.dumps(snap["odoro"])


# ---------------------------------------------------------------------------- fast fail (fake page)

ROUTER = build_router_url(REFS, NOW)
FLOW_URL = "https://online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointmentRouter"
OFF_URL = "https://visit.maccabi4u.co.il/visit/AppointmentsOrder/123456?token=SECRETTOKEN"


class FakeFrame:
    url = "about:blank"


class FakeReq:
    def __init__(self, url, method="POST", rt="xhr", body=None):
        self.url, self.method, self.resource_type = url, method, rt
        self.post_data = json.dumps(body) if body is not None else None

    async def all_headers(self):
        return {"authorization": "Bearer t", "uzlc": "z", "cookie": "c", ":path": "/x"}


class FakeResp:
    def __init__(self, url, payload, status=200, ctype="application/json", req=None):
        self.url, self.status, self._payload = url, status, payload
        self.headers = {"content-type": ctype}
        self.request = req or FakeReq(url, body={"authentication": "AUTHX"})

    async def json(self):
        return self._payload


class FakePage:
    def __init__(self, script, *, block=False, title="Maccabi 2027"):
        self.handlers = {}
        self.main_frame = FakeFrame()
        self.url = "about:blank"
        self._script, self._block, self._title = script, block, title
        self.closed = False

    def on(self, event, cb):
        self.handlers.setdefault(event, []).append(cb)

    def emit(self, event, *args):
        for cb in self.handlers.get(event, []):
            cb(*args)

    def navigate(self, url):
        self.url = self.main_frame.url = url
        self.emit("framenavigated", self.main_frame)

    async def goto(self, url, wait_until=None):
        await self._script(self)

    async def title(self):
        return self._title

    async def evaluate(self, js, arg=None):
        return self._block

    async def close(self):
        self.closed = True

    def is_closed(self):
        return self.closed


class FakeContext:
    def __init__(self, page):
        self.page = page

    async def new_page(self):
        return self.page


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(member, "SESSION_WAIT_S", 0.05)
    monkeypatch.setattr(member, "OFF_FLOW_GRACE_S", 0.02)


async def test_navigation_to_another_flow_fails_fast_with_masked_destination(fast, monkeypatch):
    monkeypatch.setattr(member, "SESSION_WAIT_S", 30.0)  # must NOT wait for this

    async def script(page):
        page.navigate(FLOW_URL)
        page.navigate(OFF_URL)

    page = FakePage(script, block=False)
    sess = member.PlaywrightSession(FakeContext(page))
    t0 = asyncio.get_running_loop().time()
    with pytest.raises(member.UnsupportedFlowError) as ei:
        await sess.fetch_session(ROUTER)
    assert asyncio.get_running_loop().time() - t0 < 2
    text = str(ei.value)
    assert "visit.maccabi4u.co.il/visit/AppointmentsOrder/#" in text
    assert "SECRETTOKEN" not in text and "123456" not in text and "?" not in text
    assert isinstance(ei.value, ProviderError) and not isinstance(ei.value, ProviderAuthError)
    snap = sess.last_trace.snapshot()
    assert snap["navigations"][-1] == "visit.maccabi4u.co.il/visit/AppointmentsOrder/#"
    assert snap["final"] == "visit.maccabi4u.co.il/visit/AppointmentsOrder/#"
    assert snap["title"] == "Maccabi #" and snap["block_suspected"] is False


async def test_transient_hop_is_tolerated_when_session_arrives(fast):
    async def script(page):
        page.navigate(OFF_URL)
        page.navigate(FLOW_URL)
        page.emit(
            "response", FakeResp("https://online.maccabi4u.co.il/x/odoro/session", {"result": "00"})
        )

    page = FakePage(script)
    sess = member.PlaywrightSession(FakeContext(page))
    capture = await sess.fetch_session(ROUTER)
    assert capture.authentication == "AUTHX"
    assert capture.headers == {"authorization": "Bearer t", "uzlc": "z"}  # no cookie, no pseudo
    snap = sess.last_trace.snapshot()
    assert snap["odoro"] == [
        {
            "path": "online.maccabi4u.co.il/x/odoro/session",
            "status": 200,
            "structure": "{result:str}",
        }
    ]


async def test_late_session_response_within_grace_wins(fast):
    async def script(page):
        page.navigate(OFF_URL)

        async def later():
            await asyncio.sleep(0.005)
            page.emit(
                "response", FakeResp("https://o.maccabi4u.co.il/x/odoro/session", {"result": "00"})
            )

        asyncio.ensure_future(later())

    sess = member.PlaywrightSession(FakeContext(FakePage(script)))
    assert (await sess.fetch_session(ROUTER)).session_url.endswith("/odoro/session")


async def test_timeout_without_session_response_names_trace_summary(fast):
    async def script(page):
        page.navigate(FLOW_URL + "?object_id=1")
        page.emit(
            "response",
            FakeResp("https://online.maccabi4u.co.il/a/b/123456", "<html>", 200, "text/html"),
        )

    page = FakePage(script, block=True)
    sess = member.PlaywrightSession(FakeContext(page))
    with pytest.raises(ProviderError, match="did not request appointment data") as ei:
        await sess.fetch_session(ROUTER)
    text = str(ei.value)
    assert "block_suspected=True" in text and "html_for_xhr=True" in text
    assert "online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointmentRouter" in text
    assert not isinstance(ei.value, member.UnsupportedFlowError)


async def test_redirect_to_login_is_session_expired(fast):
    async def script(page):
        page.navigate("https://mac.maccabi4u.co.il/login?SAMLRequest=x")

    sess = member.PlaywrightSession(FakeContext(FakePage(script)))
    with pytest.raises(SessionExpired):
        await sess.fetch_session(ROUTER)


async def test_provider_surfaces_unsupported_flow_without_relogin(provider, fac):
    fac.fetch_script = [
        member.UnsupportedFlowError("portal routed this provider type to another flow: h/p")
    ]
    with pytest.raises(member.UnsupportedFlowError):
        await provider.fetch_slots("owner", make_offer())
    assert fac.logins == 1


# ---------------------------------------------------------------------------- PickType flow

VT_URL = "https://online.maccabi4u.co.il/sonline/AppointmentOrderAPI/webapi/mac/v1/members/0/9/appointments/visit_types"
VT_BODY = {"object_type": "S", "object_id": "111", "employee_id": "222", "action_type": "1"}


def vt_item(code, virtual="1", category=3, **extra):
    return {
        "code": code, "description": f"label {code}", "virtual_or_not": virtual,
        "category_visit_type": category, **extra,
    }  # fmt: skip


def vt_payload(eligible, not_eligible=(), other=()):
    return {
        "visit_types_eligible": list(eligible),
        "visit_types_not_eligible": list(not_eligible),
        "other_visit_type_without_eligibility": list(other),
    }


def vt_capture(payload=None, body=None):
    return VisitTypesCapture(
        url=VT_URL,
        status=200,
        payload=payload or vt_payload([vt_item("2"), vt_item("5", "0", 2)]),
        request_body=body or dict(VT_BODY),
        headers={"authorization": "Bearer t", "uzlc": "z"},
    )


def appt_payload(*dates, code="00", fad=None, single=False):
    entries = [{"date": d, "calendars_counter": "1"} for d in dates]
    appointments = {"appointment": entries[0] if single else entries} if dates else None
    out = {"result_code": code, "appointments": appointments}
    if fad:
        out["first_available_date"] = fad
    return out


# -- selection rules


def test_select_clinic_single_candidate():
    choice = member.select_visit_type(vt_capture().payload, VisitType.CLINIC)
    assert (choice.code, choice.category_visit_type, choice.index) == ("2", 3, 0)


def test_select_clinic_prefers_category_3_then_first():
    payload = vt_payload([vt_item("a", "1", None), vt_item("b", "1", 3), vt_item("c", "1", 3)])
    assert member.select_visit_type(payload, VisitType.CLINIC).code == "b"
    payload = vt_payload([vt_item("a", "1", None), vt_item("b", "1", 0)])
    assert member.select_visit_type(payload, VisitType.CLINIC).code == "a"


def test_select_clinic_excludes_virtual_video_phone_errors_and_non_eligible():
    payload = vt_payload(
        [
            vt_item("v", "0", 3),  # virtual
            vt_item("video", "1", 1),
            vt_item("phone", "1", 2),
            vt_item("err", "1", 3, error_code="P0"),
            vt_item("off", "1", 3, disabled=True),
            vt_item("ok", "1", "3", error_code="00"),  # "00" is not an error; category as text
        ],
        not_eligible=[vt_item("ne", "1", 3)],
        other=[vt_item("ot", "1", 3)],
    )
    assert member.select_visit_type(payload, VisitType.CLINIC).code == "ok"


def test_select_clinic_none_raises_descriptive_error_without_values():
    payload = vt_payload(
        [vt_item("v", "0", 2, description="Zed Secretson")], not_eligible=[vt_item("ne", "1", 3)]
    )
    with pytest.raises(ProviderError, match="no in-clinic visit type") as ei:
        member.select_visit_type(payload, VisitType.CLINIC)
    text = str(ei.value)
    assert "visit_types_eligible" in text and "Zed Secretson" not in text


def test_select_remote_phone_only():
    payload = vt_payload(
        [
            vt_item("clinic", "1", 3),
            vt_item("video", "0", 1),
            vt_item("p1", "0", 2),
            vt_item("p2", "0", 2),
        ]
    )
    assert member.select_visit_type(payload, VisitType.REMOTE).code == "p1"
    assert member.select_visit_type(vt_payload([vt_item("c", "1", 3)]), VisitType.REMOTE) is None
    assert member.select_visit_type(vt_payload([]), VisitType.REMOTE) is None


def test_select_tolerates_single_object_and_bad_payloads():
    assert (
        member.select_visit_type({"visit_types_eligible": vt_item("9")}, VisitType.CLINIC).code
        == "9"
    )
    with pytest.raises(ProviderError):
        member.select_visit_type("html", VisitType.CLINIC)
    with pytest.raises(ProviderError):
        member.select_visit_type({"visit_types_eligible": ["x"]}, VisitType.CLINIC)
    assert member.eligible_codes(vt_payload([vt_item("1"), vt_item("2", "0", 2)])) == {"1", "2"}


# -- guarded builder


def test_appointments_call_first_request_matches_the_page():
    call = build_appointments_call(vt_capture(), "2", None)
    assert call.url == (
        "https://online.maccabi4u.co.il/sonline/AppointmentOrderAPI/webapi/mac/v1/members/0/9"
        "/appointments/provider_appointments"
    )
    assert json.loads(call.body) == {
        "object_type": "S", "object_id": "111", "employee_id": "222", "action_type": "1",
        "visit_type": "2", "query_month": None, "query_date": None,
        "from_time": None, "to_time": None, "last_period_date": None,
    }  # fmt: skip
    assert tuple(json.loads(call.body)) == member.APPOINTMENT_BODY_KEYS
    assert call.headers == {"authorization": "Bearer t", "uzlc": "z"}
    assert "111" not in repr(call) and "Bearer" not in repr(call)


def test_appointments_call_month_sets_time_window():
    body = json.loads(build_appointments_call(vt_capture(), "5", "202702").body)
    assert (body["query_month"], body["from_time"], body["to_time"]) == ("202702", "0000", "2359")
    assert body["query_date"] is None and body["last_period_date"] is None


@pytest.mark.parametrize(
    "bad_month",
    ["202701151030", "20270115", "2027-01", "", " 202701", "202701\n", "202713", "abcdef", 202701],
)
def test_appointments_guard_refuses_bad_months(bad_month):
    with pytest.raises(AppointmentsGuardError):
        build_appointments_call(vt_capture(), "2", bad_month)


def test_appointments_guard_refuses_unknown_visit_type_and_bad_urls():
    for code in ("999", "", "2 "):
        with pytest.raises(AppointmentsGuardError):
            build_appointments_call(vt_capture(), code, None)
    ok = {
        "headers": {},
        "object_type": "S",
        "object_id": "1",
        "employee_id": "2",
        "action_type": "1",
        "visit_type": "2",
        "query_month": None,
        "allowed_visit_types": frozenset({"2"}),
    }
    good = "https://online.maccabi4u.co.il/x/appointments/provider_appointments"
    AppointmentsCall(url=good, **ok)
    for url in (
        good + "?q=1",
        good + "/",
        good.replace("online.maccabi4u.co.il", "evil.example"),
        good.replace("https", "http"),
        "https://online.maccabi4u.co.il/x/appointments/summon_appointment",
        "https://online.maccabi4u.co.il/x/appointments/provider_appointments_x",
        "https://online.maccabi4u.co.il/x/Confirm/appointments/provider_appointments",
        "https://online.maccabi4u.co.il/x/waiting/appointments/provider_appointments",
    ):
        with pytest.raises(GuardErrors):
            AppointmentsCall(url=url, **ok)
    with pytest.raises(AppointmentsGuardError):
        AppointmentsCall(url=good, **{**ok, "object_id": ""})
    with pytest.raises(AppointmentsGuardError):
        AppointmentsCall(url=good, **{**ok, "visit_type": "3"})


GuardErrors = (AppointmentsGuardError, RequestDeniedError)


def test_appointments_builder_needs_usable_capture():
    with pytest.raises(ProviderError):
        build_appointments_call(vt_capture(body={"object_type": "S"}), "2", None)
    bad_url = VisitTypesCapture(
        url="https://online.maccabi4u.co.il/x/other", status=200, payload=vt_capture().payload,
        request_body=dict(VT_BODY), headers={},
    )  # fmt: skip
    with pytest.raises(ProviderError):
        build_appointments_call(bad_url, "2", None)


# -- denylist


@pytest.mark.parametrize(
    "method",
    ["GET", "PUT", "DELETE", "PATCH", "post", "OPTIONS", ""],
)
def test_denylist_rejects_other_methods(method):
    with pytest.raises(RequestDeniedError):
        member.check_request_allowed(
            method, "https://online.maccabi4u.co.il/a/appointments/provider_appointments"
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://online.maccabi4u.co.il/a/appointments/summon_appointment",
        "https://online.maccabi4u.co.il/a/appointments/update_appointment",
        "https://online.maccabi4u.co.il/a/appointments/replace_for_different_provider",
        "https://online.maccabi4u.co.il/a/appointments/Summon_Appointment",
        "https://online.maccabi4u.co.il/a/waiting_list/join",
        "https://online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointment/Confirm",
        "https://online.maccabi4u.co.il/sonline/CONFIRM/odoro/dialog",
        "https://online.maccabi4u.co.il/a/odoro/dialog?next=summon_appointment",
        "https://online.maccabi4u.co.il/a/odoro/session",
        "https://online.maccabi4u.co.il/a/appointments/visit_types",
        "https://online.maccabi4u.co.il/a/appointments/eligibility",
        "https://mac.maccabi4u.co.il/a/odoro/dialog",
        "https://evil.example/a/odoro/dialog",
        "http://online.maccabi4u.co.il/a/odoro/dialog",
    ],
)
def test_denylist_and_allowlist_reject(url):
    with pytest.raises(RequestDeniedError):
        member.check_request_allowed("POST", url)


def test_denylist_allows_the_two_read_endpoints():
    base = "https://online.maccabi4u.co.il/sonline/AppointmentOrderAPI/webapi/mac/v1/members/0/9"
    member.check_request_allowed("POST", base + "/appointments/provider_appointments")
    member.check_request_allowed("POST", base + "/odoro/dialog")
    assert set(member.ALLOWED_POST_SUFFIXES) == {
        "/appointments/provider_appointments",
        "/odoro/dialog",
    }
    for part in (
        "summon_appointment",
        "update_appointment",
        "replace_for_different_provider",
        "waiting",
        "confirm",
    ):
        assert part in member.FORBIDDEN_PATH_PARTS


async def test_in_page_helper_checks_denylist_before_evaluating():
    class Page(FakePage):
        evaluated = 0

        async def evaluate(self, js, arg=None):
            Page.evaluated += 1
            return {"status": 200, "text": "{}"}

    sess = member.PlaywrightSession(FakeContext(None))
    sess._page = Page(None)
    for url in (
        "https://online.maccabi4u.co.il/a/appointments/summon_appointment",
        "https://online.maccabi4u.co.il/a/Confirm",
    ):
        with pytest.raises(RequestDeniedError):
            await sess._page_post(url, {}, "{}")
    assert Page.evaluated == 0
    ok = "https://online.maccabi4u.co.il/a/appointments/provider_appointments"
    assert (await sess._page_post(ok, {}, "{}")).status == 200 and Page.evaluated == 1
    assert sess.last_post == {"status": 200, "kind": "json"}
    with pytest.raises(AppointmentsGuardError):
        await sess.post_appointments({"query_date": "20270115"})  # type: ignore[arg-type]


async def test_in_page_non_json_is_recorded_as_html():
    class Page(FakePage):
        async def evaluate(self, js, arg=None):
            return {"status": 403, "text": "<html>blocked</html>"}

    sess = member.PlaywrightSession(FakeContext(None))
    sess._page = Page(None)
    ok = "https://online.maccabi4u.co.il/a/appointments/provider_appointments"
    with pytest.raises(ProviderBlockedError):
        await sess._page_post(ok, {}, "{}")
    assert sess.last_post == {"status": 403, "kind": "html"}


# -- parsing and month planning


def test_parse_appointments_basic_and_single_object():
    data = member.parse_appointments_response(
        appt_payload(
            "2027-01-13T10:00:00",
            "2027-01-12T08:30:00",
            "2027-01-12T08:30",
            fad="2027-01-12T08:30:00",
        )
    )
    assert data.slots == [datetime(2027, 1, 12, 8, 30), datetime(2027, 1, 13, 10, 0)]
    assert data.first_available_date == "2027-01-12T08:30:00" and data.result_code == "00"
    single = member.parse_appointments_response(
        appt_payload("2027-01-12T08:30:00.000Z", single=True)
    )
    assert single.slots == [datetime(2027, 1, 12, 8, 30)]


@pytest.mark.parametrize("empty", [None, "", {}, {"appointment": []}, {"appointment": None}])
def test_parse_appointments_empty_variants(empty):
    payload = {"result_code": "00", "appointments": empty}
    assert member.parse_appointments_response(payload).slots == []
    assert member.parse_appointments_response({"result_code": "00"}).slots == []


def test_parse_appointments_f4_is_empty_not_an_error():
    data = member.parse_appointments_response({"result_code": "F4", "appointments": None})
    assert data.slots == [] and data.result_code == "F4"
    via_messages = member.parse_appointments_response({"messages": [{"result_code": "F4"}]})
    assert via_messages.result_code == "F4"


@pytest.mark.parametrize(
    "payload",
    [
        "html", None, [], {}, {"result_code": "07"}, {"result_code": None},
        {"result_code": "00", "appointments": {"appointment": ["2027-01-12"]}},
        {"result_code": "00", "appointments": {"appointment": [{"date": "12/01/2027 08:30"}]}},
        {"result_code": "00", "appointments": {"appointment": [{"date": "2027-13-12T08:30:00"}]}},
    ],
)  # fmt: skip
def test_parse_appointments_malformed(payload):
    with pytest.raises(ProviderError):
        member.parse_appointments_response(payload)


def test_malformed_appointments_error_has_key_names_only():
    with pytest.raises(ProviderError) as ei:
        member.parse_appointments_response(
            {"result_code": "00", "appointments": {"appointment": [{"who": "Zed Secretson"}]}}
        )
    assert "who" in str(ei.value) and "Zed Secretson" not in str(ei.value)


def _data(*dates, fad=None):
    return member.parse_appointments_response(
        appt_payload(*dates, fad=fad, code="00" if dates else "F4")
    )


def test_appointment_months_after_latest_month_and_cap():
    first = _data("2027-01-12T08:30:00")
    assert member.appointment_months_to_fetch(first, 3) == ["202702", "202703"]
    assert member.appointment_months_to_fetch(first, 1) == []
    assert member.appointment_months_to_fetch(first, 0) == []
    spans = _data("2026-11-12T08:30:00", "2026-12-20T08:30:00")
    assert member.appointment_months_to_fetch(spans, 4) == ["202701", "202702"]  # year boundary
    assert member.appointment_months_to_fetch(spans, 2) == []


def test_appointment_months_when_first_response_is_empty():
    assert member.appointment_months_to_fetch(_data(), 3) == []
    assert member.appointment_months_to_fetch(_data(fad="2027-02-03T09:00:00"), 3) == [
        "202702", "202703", "202704",
    ]  # fmt: skip


# -- provider with the PickType flow


@pytest.fixture
def pick(fac):
    fac.capture = vt_capture()
    return fac


async def test_picktype_clinic_flow_pages_months_with_guarded_calls(provider, pick, caplog):
    pick.appointments = {
        None: appt_payload("2027-01-13T10:00:00", "2027-01-12T08:30:00"),
        "202702": appt_payload("2027-02-03T09:00:00", "2027-01-13T10:00:00"),
        "202703": appt_payload(code="F4"),
    }
    slots = await provider.fetch_slots("owner", make_offer())
    assert slots == (
        datetime(2027, 1, 12, 8, 30),
        datetime(2027, 1, 13, 10, 0),
        datetime(2027, 2, 3, 9, 0),
    )
    calls = pick.sessions[0].appointment_calls
    assert [c.query_month for c in calls] == [None, "202702", "202703"]
    assert {c.visit_type for c in calls} == {"2"}
    assert pick.sessions[0].dialogs == []  # never an odoro/dialog in this flow
    assert pick.sessions[0].released == 1


async def test_picktype_month_failure_returns_partial(provider, pick, caplog):
    pick.appointments = {
        None: appt_payload("2027-01-12T08:30:00"),
        "202702": ProviderError("boom"),
        "202703": appt_payload("2027-03-01T09:00:00"),
    }
    with caplog.at_level(logging.WARNING):
        slots = await provider.fetch_slots("owner", make_offer())
    assert slots == (datetime(2027, 1, 12, 8, 30),)
    assert [c.query_month for c in pick.sessions[0].appointment_calls] == [None, "202702"]
    assert "202702" in caplog.text and "boom" not in caplog.text


async def test_picktype_f4_first_response_is_empty_result(provider, pick):
    pick.appointments = {None: {"result_code": "F4", "appointments": None}}
    assert await provider.fetch_slots("owner", make_offer()) == ()
    assert len(pick.sessions[0].appointment_calls) == 1


async def test_picktype_empty_first_response_with_first_available_date(provider, pick):
    pick.appointments = {
        None: appt_payload(code="F4", fad="2027-02-03T09:00:00"),
        "202702": appt_payload("2027-02-03T09:00:00"),
        "202703": appt_payload(code="F4"),
        "202704": appt_payload(code="F4"),
    }
    assert await provider.fetch_slots("owner", make_offer()) == (datetime(2027, 2, 3, 9, 0),)
    assert [c.query_month for c in pick.sessions[0].appointment_calls] == [
        None,
        "202702",
        "202703",
        "202704",
    ]


async def test_picktype_first_month_failure_propagates(provider, pick):
    pick.appointments = {None: ProviderBlockedError("html")}
    with pytest.raises(ProviderBlockedError):
        await provider.fetch_slots("owner", make_offer())


async def test_picktype_without_clinic_type_is_descriptive_error(provider, pick):
    pick.capture = vt_capture(vt_payload([vt_item("v", "0", 2)]))
    with pytest.raises(ProviderError, match="no in-clinic visit type"):
        await provider.fetch_slots("owner", make_offer())
    assert pick.sessions[0].appointment_calls == []


async def test_picktype_remote_offer_uses_phone_type(provider, pick):
    pick.appointments = {None: appt_payload("2027-01-14T11:00:00")}
    offer = make_offer(VisitType.REMOTE)
    assert await provider.fetch_slots("owner", offer) == (datetime(2027, 1, 14, 11, 0),)
    assert {c.visit_type for c in pick.sessions[0].appointment_calls} == {"5"}


async def test_picktype_remote_offer_without_phone_type_returns_own_slots(provider, pick):
    pick.capture = vt_capture(vt_payload([vt_item("c", "1", 3)]))
    offer = make_offer(VisitType.REMOTE)
    assert await provider.fetch_slots("owner", offer) == offer.slots
    assert pick.sessions[0].appointment_calls == []


async def test_odoro_flow_with_remote_offer_returns_own_slots(provider, fac):
    offer = make_offer(VisitType.REMOTE)  # summons type "3", but the portal answers with odoro
    assert await provider.fetch_slots("owner", offer) == offer.slots
    assert fac.sessions[0].dialogs == []


async def test_picktype_cap_of_one_makes_only_the_first_call(secrets, fac, clock):
    fac.capture = vt_capture()
    fac.appointments = {None: appt_payload("2027-01-12T08:30:00")}
    p = MemberSlotProvider(
        secrets, factory=fac, clock=clock, sleep=_nosleep, now=lambda: NOW,
        max_months=1, start_reaper=False,
    )  # fmt: skip
    await p.fetch_slots("owner", make_offer())
    assert len(fac.sessions[0].appointment_calls) == 1
    await p.aclose()


# -- options step


def options_payload():
    return {
        "result": "00",
        "session_id": "sid-1",
        "message": ["pick one 123456"],
        "request": {
            "@type": "options",
            "options": {"opt": [{"code": "1", "text": "alpha"}, {"code": "2", "text": "beta"}]},
            "appoint": None,
        },
        "error_Message": "",
    }


def test_session_kind_classification():
    assert member.session_kind(session_payload([])) == "calendar"
    assert member.session_kind(options_payload()) == "options"
    assert member.session_kind({"request": {"options": {"opt": []}}}) == "options"
    assert member.session_kind({"request": {"appoint": None, "options": None}}) == "other"
    assert member.session_kind("x") == "other"


def test_options_payload_raises_distinct_error_with_structure_only():
    with pytest.raises(member.OptionsStepError) as ei:
        parse_session_response(options_payload())
    text = str(ei.value)
    assert "question" in text and "2 options" in text and "alpha" not in text
    assert isinstance(ei.value, ProviderError) and not isinstance(ei.value, ProviderAuthError)


async def test_options_step_is_not_answered_and_session_is_kept(provider, fac):
    fac.capture = make_capture(options_payload())
    with pytest.raises(member.OptionsStepError):
        await provider.fetch_slots("owner", make_offer())
    session = fac.sessions[0]
    assert session.dialogs == [] and session.closed is False and session.released == 1
    assert not provider._book.is_locked("owner")


# -- fake page: both flows are expected destinations


async def test_visit_types_response_is_captured_and_picktype_is_not_off_flow(fast):
    vt_resp = FakeResp(VT_URL, vt_payload([vt_item("2")]), req=FakeReq(VT_URL, body=VT_BODY))

    async def script(page):
        page.navigate(FLOW_URL)
        page.navigate(
            "https://online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointment/PickType//?a=1"
        )
        page.emit("response", vt_resp)

    page = FakePage(script)
    sess = member.PlaywrightSession(FakeContext(page))
    capture = await sess.fetch_session(ROUTER)
    assert isinstance(capture, VisitTypesCapture)
    assert capture.request_body == VT_BODY
    assert capture.headers == {"authorization": "Bearer t", "uzlc": "z"}
    snap = sess.last_trace.snapshot()
    assert snap["navigations"][-1].endswith("/NewAppointment/PickType//")
    assert snap["odoro"][0]["structure"].startswith("{visit_types_eligible:list[")


async def test_odoro_destination_is_expected_too(fast):
    async def script(page):
        page.navigate(FLOW_URL)
        page.navigate(
            "https://online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointment/Odoro/"
        )
        page.emit(
            "response", FakeResp("https://o.maccabi4u.co.il/x/odoro/session", {"result": "00"})
        )

    sess = member.PlaywrightSession(FakeContext(FakePage(script)))
    assert isinstance(await sess.fetch_session(ROUTER), SessionCapture)


async def test_other_appointment_order_routes_fail_fast(fast, monkeypatch):
    monkeypatch.setattr(member, "SESSION_WAIT_S", 30.0)

    async def script(page):
        page.navigate(
            "https://online.maccabi4u.co.il/sonline/appointmentOrder/NewAppointment/Gynecology/CPT/?a=1"
        )

    sess = member.PlaywrightSession(FakeContext(FakePage(script)))
    with pytest.raises(member.UnsupportedFlowError, match="Gynecology/CPT"):
        await sess.fetch_session(ROUTER)


async def test_dom_facts_returns_page_evaluation(fast):
    class Page(FakePage):
        async def wait_for_selector(self, sel, timeout=None):
            return None

        async def evaluate(self, js, arg=None):
            return {"radiogroups": 1, "radios": [], "continue_button": {"present": False}}

    sess = member.PlaywrightSession(FakeContext(None))
    sess._page = Page(None)
    assert (await sess.dom_facts())["radiogroups"] == 1
    sess._page = None
    assert await sess.dom_facts() == {}


# ---------------------------------------------------------------------------- answering a notice

ACK = "להמשך"


def notice_payload(items=None, sid="sid-1", kind="options", message=("bring your card",)):
    items = [{"code": "1", "description": ACK}] if items is None else items
    return {
        "result": "00",
        "session_id": sid,
        "message": list(message),
        "request": {"@type": kind, "options": {"opt": items}, "appoint": None},
        "error_Message": "",
    }


def opt_capture(payload=None):
    return make_capture(payload or notice_payload())


def test_response_kinds_are_only_month_or_short_option_code():
    url = "https://h/x/odoro/dialog"
    base = {"url": url, "headers": {}, "session_id": "s", "authentication": "a"}
    assert DialogCall(**base, month="202702").response == "202702"
    for code in ("1", "12", "0", "99"):
        call = DialogCall(**base, option_code=code)
        assert call.response == code and json.loads(call.body)["response"] == code
    for bad in (
        "123", "202701", "202701151030", "20270115", "", "x", " 1", "1 ", "1\n", "\t1", "１",
        "1" * 7, "1" * 8, "1" * 12, None, 1,
    ):  # fmt: skip
        with pytest.raises(DialogGuardError):
            DialogCall(**base, option_code=bad)
    for n in (1, 2, 3, 4, 5, 7, 8, 12):
        with pytest.raises(DialogGuardError):
            DialogCall(**base, month="1" * n)  # a month must be exactly six digits
    with pytest.raises(DialogGuardError):
        DialogCall(**base, month="202702", option_code="1")  # never both
    with pytest.raises(DialogGuardError):
        DialogCall(**base)  # never neither
    with pytest.raises(DialogGuardError):
        DialogCall(
            **{**base, "url": "https://h/x/appointments/summon_appointment"}, option_code="1"
        )


@pytest.mark.parametrize(
    "label", [ACK, "המשך", "אישור", " המשך ", "המשך.", "אישור!", "־המשך", "\u200fהמשך\n"]
)
def test_option_answer_accepts_acknowledgement_labels(label):
    prev = notice_payload([{"code": "1", "description": label}])
    call = member.build_option_call(opt_capture(prev), prev, 0, "1")
    assert call.option_code == "1" and call.month is None
    assert json.loads(call.body) == {
        "session_id": "sid-1", "authentication": "auth-const", "response": "1",
    }  # fmt: skip
    assert call.url.endswith("/odoro/dialog")


def _refusal_cases():
    ack = {"code": "1", "description": ACK}
    return {
        "two items, one allowed": (notice_payload([ack, {"code": "2", "description": ACK}]), 0, "1"),
        "two items, other label": (notice_payload([ack, {"code": "2", "description": "ביטול"}]), 0, "1"),
        "no items": (notice_payload([]), 0, "1"),
        "label not on list": (notice_payload([{"code": "1", "description": "ביטול"}]), 0, "1"),
        "label empty": (notice_payload([{"code": "1", "description": ""}]), 0, "1"),
        "label missing": (notice_payload([{"code": "1"}]), 0, "1"),
        "label contains allowed word": (notice_payload([{"code": "1", "description": "ביטול המשך"}]), 0, "1"),
        "code not offered": (notice_payload([ack]), 0, "2"),
        "three digit code": (notice_payload([{"code": "123", "description": ACK}]), 0, "123"),
        "code not digits": (notice_payload([{"code": "a", "description": ACK}]), 0, "a"),
        "code with space": (notice_payload([ack]), 0, " 1"),
        "code int": (notice_payload([ack]), 0, 1),
        "previous was a calendar": (session_payload([]), 0, "1"),
        "previous was another step": (notice_payload([ack], kind="field") | {"request": {"@type": "field"}}, 0, "1"),
        "previous missing": (None, 0, "1"),
        "limit reached": (notice_payload([ack]), 3, "1"),
        "limit exceeded": (notice_payload([ack]), 4, "1"),
        "other session": (notice_payload([ack], sid="another"), 0, "1"),
        "item not an object": (notice_payload(["1"]), 0, "1"),
    }  # fmt: skip


@pytest.mark.parametrize("case", list(_refusal_cases()))
def test_option_answer_refusals(case):
    previous, answered, code = _refusal_cases()[case]
    with pytest.raises(member.OptionsGuardError) as ei:
        member.build_option_call(opt_capture(), previous, answered, code)
    assert isinstance(ei.value, DialogGuardError) and not isinstance(ei.value, ProviderError)


def test_option_guard_messages_do_not_echo_values():
    prev = notice_payload([{"code": "1", "description": "Zed Secretson"}])
    with pytest.raises(member.OptionsGuardError) as ei:
        member.build_option_call(opt_capture(), prev, 0, "1")
    assert "Zed" not in str(ei.value)


def test_trim_label_handles_hebrew_punctuation():
    assert member._trim_label(" ־המשך׳ ") == "המשך"
    assert member._trim_label("...") == ""


# -- provider: the dialog after an options notice


def two_months_calendar(**extra):
    return session_payload([day("20270112", "0830")], last="202701", **extra)


async def test_notice_is_answered_then_calendar_is_read(provider, fac):
    fac.capture = opt_capture()
    fac.dialogs = {"1": two_months_calendar()}  # the answer's response, without a session id
    del fac.dialogs["1"]["session_id"]
    slots = await provider.fetch_slots("owner", make_offer())
    assert slots == (datetime(2027, 1, 12, 8, 30),)
    session = fac.sessions[0]
    assert [c.response for c in session.dialogs] == ["1"]
    assert session.dialogs[0].option_code == "1"
    assert json.loads(session.dialogs[0].body)["session_id"] == "sid-1"  # carried over


async def test_calendar_after_notice_is_paged_with_months_only(provider, fac):
    fac.capture = opt_capture()
    fac.dialogs = {
        "1": session_payload([day("20270112", "0830")], last="202702"),
        "202702": dialog_payload([day("20270203", "0900")]),
    }
    slots = await provider.fetch_slots("owner", make_offer())
    assert slots == (datetime(2027, 1, 12, 8, 30), datetime(2027, 2, 3, 9, 0))
    sent = [c.response for c in fac.sessions[0].dialogs]
    assert sent == ["1", "202702"]
    assert all(re.fullmatch(r"[0-9]{1,2}|[0-9]{6}", r) for r in sent)


async def test_three_notices_are_answered_but_a_fourth_is_not(provider, fac):
    fac.capture = opt_capture()
    fac.dialogs = {"1": notice_payload()}  # every answer is followed by another notice
    with pytest.raises(member.OptionsStepError, match="at most 3"):
        await provider.fetch_slots("owner", make_offer())
    assert [c.response for c in fac.sessions[0].dialogs] == ["1", "1", "1"]


async def test_two_notices_then_calendar_succeeds(provider, fac):
    fac.capture = opt_capture()
    fac.dialogs = {"1": [notice_payload(), two_months_calendar()]}  # scripted, in order
    slots = await provider.fetch_slots("owner", make_offer())
    assert slots == (datetime(2027, 1, 12, 8, 30),)
    assert [c.response for c in fac.sessions[0].dialogs] == ["1", "1"]


@pytest.mark.parametrize("step", ["field", "date", "end", "mystery"])
async def test_step_after_the_answer_stops_everything(provider, fac, step):
    fac.capture = opt_capture()
    fac.dialogs = {
        "1": {
            "result": "00",
            "session_id": "sid-1",
            "request": {"@type": step, "x": "Zed Secretson"},
        }
    }
    with pytest.raises(ProviderError, match="unsupported step") as ei:
        await provider.fetch_slots("owner", make_offer())
    assert not isinstance(ei.value, member.OptionsStepError)
    assert step in str(ei.value) and "Zed Secretson" not in str(ei.value)
    assert [c.response for c in fac.sessions[0].dialogs] == ["1"]  # nothing further sent


async def test_first_response_of_unknown_step_sends_nothing(provider, fac):
    fac.capture = make_capture({"result": "00", "session_id": "s", "request": {"@type": "date"}})
    with pytest.raises(ProviderError, match="unsupported step"):
        await provider.fetch_slots("owner", make_offer())
    assert fac.sessions[0].dialogs == []


async def test_multi_option_question_is_never_answered(provider, fac):
    payload = notice_payload(
        [{"code": "1", "description": ACK}, {"code": "2", "description": "ביטול"}]
    )
    fac.capture = opt_capture(payload)
    with pytest.raises(member.OptionsStepError) as ei:
        await provider.fetch_slots("owner", make_offer())
    text = str(ei.value)
    assert "not answered" in text and "opt:list[{code:str,description:str}]" in text
    assert ACK not in text and "ביטול" not in text
    assert fac.sessions[0].dialogs == []


@pytest.mark.parametrize(
    "items",
    [[{"code": "1", "description": "ביטול"}], [{"code": "123", "description": ACK}]],
)
async def test_single_unacceptable_option_is_not_answered(provider, fac, items):
    fac.capture = opt_capture(notice_payload(items))
    with pytest.raises(member.OptionsStepError, match="not answered"):
        await provider.fetch_slots("owner", make_offer())
    assert fac.sessions[0].dialogs == []


async def test_advance_reports_each_options_step(fac):
    fac.dialogs = {"1": notice_payload([{"code": "1", "description": "ביטול"}])}
    seen = []
    session = FakeSession(fac)
    with pytest.raises(member.OptionsStepError):
        await member.advance_to_calendar(
            session,
            opt_capture(),
            on_options=lambda p, answered, what: seen.append((answered, what)),
        )
    assert seen == [(True, "acknowledgement"), (False, "unknown-label")]


async def test_remote_offer_with_only_an_acknowledgement_gets_own_slots(provider, fac):
    fac.capture = opt_capture()
    fac.dialogs = {"1": two_months_calendar()}
    offer = make_offer(VisitType.REMOTE)
    assert await provider.fetch_slots("owner", offer) == offer.slots  # not attributable to phone
    assert [c.response for c in fac.sessions[0].dialogs] == ["1"]


# ---------------------------------------------------------------------------- visit type and terminal

C, R = VisitType.CLINIC, VisitType.REMOTE
PHONE = {"code": "1", "description": "תור טלפוני"}
CLINIC = {"code": "2", "description": "תור במרפאה"}
FINISH = {"code": "1", "description": "סיום"}


def question(items, message=("בחר את סוג הביקור:",)):
    return notice_payload(items, message=message)


def test_visit_type_question_picks_the_wanted_option():
    q = question([PHONE, CLINIC])
    assert member.plan_option_answer(q, 0, C) == member.OptionPlan("2", "visit-type:clinic")
    assert member.plan_option_answer(q, 0, R) == member.OptionPlan("1", "visit-type:remote")
    reordered = question([CLINIC, PHONE])
    assert member.plan_option_answer(reordered, 0, C).code == "2"


def test_visit_type_labels_are_normalised():
    q = question(
        [
            {"code": "7", "description": "  תור   טלפוני. "},
            {"code": "8", "description": "־תור במרפאה"},
        ]
    )
    assert member.plan_option_answer(q, 0, C).code == "8"
    assert member.normalize_label("  תור \t במרפאה: ") == "תור במרפאה"


def _reason(payload, answers=0, wanted=C):
    with pytest.raises(member.OptionsGuardError) as ei:
        member.plan_option_answer(payload, answers, wanted)
    return ei.value.reason


def test_visit_type_refusals_carry_reasons():
    assert _reason(question([CLINIC, {"code": "1", "description": "ביטול"}])) == "unknown-label"
    assert _reason(question([CLINIC, {"code": "1", "description": ACK}])) == "unknown-label"
    assert _reason(question([CLINIC, {"code": "1", "description": "סיום"}])) == "unknown-label"
    assert _reason(question([CLINIC])) == "unknown-label"  # a lone visit-type label is no notice
    dup = [CLINIC, {"code": "3", "description": "תור במרפאה"}]
    assert _reason(question(dup)) == "duplicate"
    five = [{"code": str(i), "description": "תור במרפאה"} for i in range(1, 6)]
    assert _reason(question(five)) == "too-many"
    assert _reason(question([PHONE, CLINIC]), wanted=None) == "no-wanted"
    assert _reason(question([PHONE, CLINIC]), answers=3) == "limit"
    assert (
        _reason(
            question(
                [
                    {"code": "1", "description": "תור במרפאה"},
                    {"code": "1", "description": "תור טלפוני"},
                ]
            )
        )
        == "bad-code"
    )
    assert _reason(question([{"code": "100", "description": "תור במרפאה"}, PHONE])) == "bad-code"


def test_two_to_four_options_and_a_missing_wanted_type(monkeypatch):
    monkeypatch.setitem(member.VISIT_TYPE_LABELS, "תור פרונטלי", C)  # the table is extensible
    monkeypatch.setitem(member.VISIT_TYPE_LABELS, "תור וידאו", R)
    frontal = {"code": "3", "description": "תור פרונטלי"}
    video = {"code": "4", "description": "תור וידאו"}
    three = question([PHONE, CLINIC, frontal])
    assert member.plan_option_answer(three, 0, R).code == "1"
    assert _reason(three, wanted=C) == "duplicate"  # two options of the wanted type
    four = question([PHONE, CLINIC, frontal, video])
    assert _reason(four, wanted=R) == "duplicate"
    assert _reason(question([CLINIC, frontal]), wanted=R) == "wanted-missing"
    assert _reason(question([PHONE, video]), wanted=C) == "wanted-missing"
    assert (
        _reason(question([CLINIC, frontal, {"code": "5", "description": "x"}])) == "unknown-label"
    )


def test_terminal_notice_is_never_answered():
    assert _reason(notice_payload([FINISH])) == "terminal"
    assert _reason(notice_payload([{"code": "1", "description": " סיום! "}])) == "terminal"
    assert (
        _reason(notice_payload([{"code": "1", "description": "סיום"}]), wanted=None) == "terminal"
    )
    assert _reason(notice_payload([{"code": "1", "description": "xyz"}])) == "unknown-label"


def test_builder_for_visit_type_checks_code_and_limit():
    q = question([PHONE, CLINIC])
    call = member.build_option_call(opt_capture(q), q, 2, "2", C)
    assert call.option_code == "2"
    for code in ("1", "3", "12", "02", "x", " 2", None, 2):
        with pytest.raises(member.OptionsGuardError):
            member.build_option_call(opt_capture(q), q, 0, code, C)
    with pytest.raises(member.OptionsGuardError) as ei:
        member.build_option_call(opt_capture(q), q, 3, "2", C)
    assert ei.value.reason == "limit"
    with pytest.raises(member.OptionsGuardError):
        member.build_option_call(opt_capture(q), q, 0, "2", None)
    with pytest.raises(member.OptionsGuardError):
        member.build_option_call(opt_capture(q | {"session_id": "other"}), q, 0, "2", C)


async def test_visit_type_question_is_answered_for_clinic_offers(provider, fac):
    fac.capture = opt_capture(question([PHONE, CLINIC]))
    fac.dialogs = {"2": two_months_calendar()}
    assert await provider.fetch_slots("owner", make_offer()) == (datetime(2027, 1, 12, 8, 30),)
    assert [c.response for c in fac.sessions[0].dialogs] == ["2"]


async def test_visit_type_question_is_answered_for_remote_offers(provider, fac):
    fac.capture = opt_capture(question([PHONE, CLINIC]))
    fac.dialogs = {"1": two_months_calendar()}
    offer = make_offer(VisitType.REMOTE, slots=(datetime(2027, 3, 1, 9, 0),))
    assert await provider.fetch_slots("owner", offer) == (datetime(2027, 1, 12, 8, 30),)
    assert [c.response for c in fac.sessions[0].dialogs] == ["1"]


async def test_acknowledgement_then_visit_type_then_calendar(provider, fac):
    fac.capture = opt_capture()
    fac.dialogs = {"1": [question([PHONE, CLINIC])], "2": [two_months_calendar()]}
    assert await provider.fetch_slots("owner", make_offer())
    assert [c.response for c in fac.sessions[0].dialogs] == ["1", "2"]


async def test_wanted_visit_type_missing_returns_own_slots_or_nothing(provider, fac, monkeypatch):
    monkeypatch.setitem(member.VISIT_TYPE_LABELS, "תור פרונטלי", C)
    monkeypatch.setitem(member.VISIT_TYPE_LABELS, "תור וידאו", R)
    only_clinic = question([CLINIC, {"code": "3", "description": "תור פרונטלי"}])
    fac.capture = opt_capture(only_clinic)
    remote = make_offer(VisitType.REMOTE)
    assert await provider.fetch_slots("owner", remote) == remote.slots
    only_remote = question([PHONE, {"code": "4", "description": "תור וידאו"}])
    fac.capture = opt_capture(only_remote)
    assert await provider.fetch_slots("owner", make_offer()) == ()
    assert all(s.dialogs == [] for s in fac.sessions)  # nothing was answered


async def test_mixed_known_and_unknown_labels_are_not_answered(provider, fac):
    fac.capture = opt_capture(question([CLINIC, {"code": "1", "description": "ביטול"}]))
    with pytest.raises(member.OptionsStepError, match="not answered"):
        await provider.fetch_slots("owner", make_offer())
    assert fac.sessions[0].dialogs == []


async def test_five_options_are_not_answered(provider, fac):
    five = [{"code": str(i), "description": "תור במרפאה"} for i in range(1, 6)]
    fac.capture = opt_capture(question(five))
    with pytest.raises(member.OptionsStepError, match="too many"):
        await provider.fetch_slots("owner", make_offer())
    assert fac.sessions[0].dialogs == []


async def test_terminal_notice_after_acknowledgement_returns_empty_tuple(provider, fac, caplog):
    fac.capture = opt_capture(notice_payload(message=("bring your card",)))
    fac.dialogs = {"1": notice_payload([FINISH], message=("Zed Secretson 0501234567",))}
    with caplog.at_level(logging.INFO, logger="tor_finder.providers.member"):
        slots = await provider.fetch_slots("owner", make_offer())
    assert slots == ()
    session = fac.sessions[0]
    assert [c.response for c in session.dialogs] == ["1"]  # the finish option is not answered
    assert session.released == 1 and session.closed is False
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 1 and "Zed" not in caplog.text and "0501234567" not in caplog.text
    assert not provider._book.is_locked("owner")


async def test_terminal_notice_first_returns_empty_for_any_offer(provider, fac):
    fac.capture = opt_capture(notice_payload([FINISH]))
    assert await provider.fetch_slots("owner", make_offer()) == ()
    assert await provider.fetch_slots("owner", make_offer(VisitType.REMOTE)) == ()
    assert fac.sessions[0].dialogs == []


async def test_answers_count_toward_the_limit_of_three(provider, fac):
    fac.capture = opt_capture()  # ack (1), visit type (2), ack (3), then a fourth question
    fac.dialogs = {
        "1": [question([PHONE, CLINIC]), notice_payload()],
        "2": [notice_payload()],
    }
    fac.dialogs["1"].append(notice_payload())  # unreachable guard against over-answering
    with pytest.raises(member.OptionsStepError, match="at most 3"):
        await provider.fetch_slots("owner", make_offer())
    assert len(fac.sessions[0].dialogs) == 3


# -- verify_login ---------------------------------------------------------------------


async def test_verify_login_logs_in_once_and_requests_nothing_else(provider, fac):
    assert await provider.verify_login("owner") is None
    assert fac.logins == 1
    session = fac.sessions[0]
    assert session.logged_in and not session.closed
    assert session.fetches == 0 and session.dialogs == [] and session.appointment_calls == []
    assert fac.router_urls == []


async def test_verify_login_reuses_the_session(provider, fac):
    await provider.verify_login("owner")
    await provider.verify_login("owner")
    assert fac.logins == 1 and len(fac.sessions) == 1


async def test_verify_login_then_fetch_slots_logs_in_once(provider, fac):
    await provider.verify_login("owner")
    await provider.fetch_slots("owner", make_offer())
    assert fac.logins == 1 and len(fac.sessions) == 1
    assert fac.sessions[0].fetches == 1


async def test_verify_login_rejected_locks_out_until_reset(provider, fac):
    fac.login_errors = [ProviderAuthError("login rejected by the portal")]
    with pytest.raises(ProviderAuthError):
        await provider.verify_login("owner")
    assert fac.sessions[0].closed
    with pytest.raises(ProviderAuthError, match="locked"):
        await provider.verify_login("owner")
    with pytest.raises(ProviderAuthError, match="locked"):
        await provider.fetch_slots("owner", make_offer())
    assert fac.logins == 1
    provider.reset("owner")
    await provider.verify_login("owner")
    assert fac.logins == 2


async def test_verify_login_enforces_min_interval_with_retry_after(provider, fac, clock):
    await provider.verify_login("owner")
    await provider._drop_session("owner", provider._entries["owner"])
    clock.t += 100
    with pytest.raises(ProviderError, match="rate-limited") as info:
        await provider.verify_login("owner")
    assert not isinstance(info.value, ProviderAuthError)
    assert info.value.retry_after == 501
    assert fac.logins == 1
    clock.t += 501
    await provider.verify_login("owner")
    assert fac.logins == 2


async def test_verify_login_missing_credentials_does_not_lock_out(provider, fac, secrets):
    with pytest.raises(ProviderAuthError, match="not found"):
        await provider.verify_login("absent")
    assert fac.logins == 0 and fac.sessions == []
    assert not provider._book.is_locked("absent")
    (secrets / "absent").write_text(f"{SECRET_ID}\n{SECRET_PW}\n", encoding="utf-8")
    await provider.verify_login("absent")
    assert fac.logins == 1


async def test_verify_login_leaks_no_credentials(provider, fac, secrets, caplog):
    (secrets / "bad").write_text("not-an-id\n", encoding="utf-8")
    fac.login_errors = [None, ProviderAuthError("login rejected by the portal")]
    errors = []
    with caplog.at_level(logging.DEBUG):
        await provider.verify_login("owner")
        for ref in ("bad", "absent", "../owner"):
            with pytest.raises(ProviderAuthError) as info:
                await provider.verify_login(ref)
            errors.append(str(info.value))
        provider.reset("owner")
        await provider._drop_session("owner", provider._entries["owner"])
        with pytest.raises(ProviderAuthError) as info:
            await provider.verify_login("owner")
        errors.append(str(info.value))
    for text in (*errors, caplog.text):
        assert SECRET_PW not in text and SECRET_ID not in text and "not-an-id" not in text
