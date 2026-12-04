"""Tests for tools/member_probe.py: report building only (no browser, no network)."""

import importlib.util
import json
import os
import stat
from datetime import datetime
from pathlib import Path

import pytest

from tor_finder.contracts import Offer, VisitType

_PATH = Path(__file__).resolve().parents[2] / "tools" / "member_probe.py"
_spec = importlib.util.spec_from_file_location("member_probe", _PATH)
mp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mp)

FAKE_NAME = "Zed Secretson"
FAKE_PHONE = "0501234567"
FAKE_AUTH = "AUTHCONST99"
FAKE_SID = "SESSION-ID-ZZZ"


def session_payload():
    return {
        "result": "00",
        "session_id": FAKE_SID,
        "message": [FAKE_NAME],
        "request": {
            "@type": "appoint",
            "member_name": FAKE_NAME,
            "phone": FAKE_PHONE,
            "authentication": FAKE_AUTH,
            "appoint": {
                "months": {"view_month": "202701", "first_month": "202701", "last_month": "202702"},
                "days": {
                    "day": [
                        {"dayDate": "20270112", "times": {"time": ["0830", "0900"]}},
                        {"dayDate": "20270113", "times": {"time": "1000"}},
                    ]
                },
            },
        },
        "error_Message": "",
    }


def offer(doctor_id, visit, slot):
    return Offer(
        doctor_id=doctor_id,
        doctor_name="n",
        city_code="1",
        city_name="c",
        address="a",
        visit_type=visit,
        slots=(slot,),
        booking_url=None,
        source="public",
    )


def test_mask_digits():
    assert mp.mask_digits("/members/0/123456789/appointments/v1") == "/members/0/#/appointments/v1"
    assert mp.mask_digits("1983-08-05") == "#-#-#"


def test_masked_path_drops_query_and_masks():
    url = "https://online.maccabi4u.co.il/sonline/Api/members/0/123456789/x?token=abc#frag"
    assert mp.masked_path(url) == "online.maccabi4u.co.il/sonline/Api/members/0/#/x"
    assert mp.masked_path("https://evil.example/987654321/p") == "other-host/#/p"
    assert mp.masked_path("") == "other-host"


def test_structure_drops_values_and_merges_list_items():
    s = mp.structure_of(
        {
            "name": FAKE_NAME,
            "n": 3,
            "ok": True,
            "none": None,
            "items": [{"a": "x"}, {"a": "y", "b": 1}, {"a": 5}],
            "one": {"times": {"time": "0830"}},
            "20270112": "dateKey",
        }
    )
    dumped = json.dumps(s)
    assert FAKE_NAME not in dumped and "0830" not in dumped and "dateKey" not in dumped
    assert s["name"] == "str" and s["n"] == "int" and s["ok"] == "bool" and s["none"] == "null"
    assert s["items"]["__list__"] == 3
    assert set(s["items"]["__item__"]) == {"a", "b"}
    assert s["items"]["__item__"]["a"] == "int|str"
    assert s["one"]["times"]["time"] == "str"  # the single-object quirk stays visible
    assert "#" in s and "20270112" not in s  # digit-bearing keys are masked


def test_analyze_session_has_counts_months_and_no_values():
    out = mp.analyze_session(200, session_payload())
    assert out["http_status"] == 200 and out["result"] == "00"
    assert out["months"] == {
        "view_month": "202701",
        "first_month": "202701",
        "last_month": "202702",
    }
    assert out["parsed"] is True and out["days"] == 2 and out["times"] == 3
    dumped = json.dumps(out)
    for secret in (FAKE_NAME, FAKE_PHONE, FAKE_AUTH, FAKE_SID, "20270112"):
        assert secret not in dumped


def test_analyze_dialog_and_malformed():
    out = mp.analyze_dialog(
        "202702", 200, {"result": "00", "request": {"appoint": {"days": {"day": []}}}}
    )
    assert out["month"] == "202702" and out["days"] == 0 and out["times"] == 0
    bad = mp.analyze_dialog("202702", 200, {"x": FAKE_NAME})
    assert bad["parsed"] is False and "days" not in bad
    assert FAKE_NAME not in json.dumps(bad)
    # non-conforming values are never echoed
    odd = mp.analyze_dialog("2027-02 secret", 200, {"result": "a long secret result"})
    assert odd["month"] is None and odd["result"] is None


def test_guard_check_refuses_everything_bad():
    out = mp.check_guard()
    assert out["exercised"] is True
    assert out["refused"] == out["of"] and out["six_digit_accepted"] is True


def test_build_report_all_ok_and_error_classes_only():
    rec = mp.Recorder()
    with rec.step("a") as info:
        info["x"] = 1
    report = rec.build({"headless": True})
    assert report["all_ok"] is True and report["steps"]["a"]["ok"] is True

    rec = mp.Recorder()
    with pytest.raises(RuntimeError), rec.step("login"):
        raise RuntimeError(f"password {FAKE_AUTH} wrong")
    report = rec.build({})
    assert report["all_ok"] is False
    assert report["errors"] == [
        {"step": "login", "error_class": "RuntimeError", "message": "password AUTHCONST# wrong"}
    ]
    assert "99" not in json.dumps(report)
    assert report["steps"]["login"]["ok"] is False


def test_report_contains_no_personal_values_end_to_end():
    rec = mp.Recorder()
    with rec.step("session") as info:
        info.update(mp.analyze_session(200, session_payload()))
    with rec.step("login") as info:
        info["final_path"] = mp.masked_path(
            "https://online.maccabi4u.co.il/sonline/homepage/123456789/?a=b"
        )
    text = json.dumps(rec.build({"headless": False}))
    for secret in (FAKE_NAME, FAKE_PHONE, FAKE_AUTH, FAKE_SID, "123456789"):
        assert secret not in text
    summary = mp.format_summary(json.loads(text))
    for secret in (FAKE_NAME, FAKE_PHONE, FAKE_AUTH, FAKE_SID, "123456789"):
        assert secret not in summary
    assert "session" in summary and "login" in summary


def test_summary_lists_month_calls():
    report = {
        "version": 1,
        "all_ok": True,
        "elapsed_s": 3.0,
        "errors": [],
        "steps": {
            "dialog": {
                "ok": True,
                "elapsed_s": 1.0,
                "calls": [{"month": "202702", "http_status": 200, "days": 4, "times": 9}],
            }
        },
    }
    assert "month=202702 http=200 days=4 times=9" in mp.format_summary(report)


def test_write_report_mode_0600_even_over_existing_file(tmp_path):
    path = tmp_path / "sub" / "probe-report.json"
    path.parent.mkdir()
    path.write_text("old")
    os.chmod(path, 0o644)
    mp.write_report({"a": 1}, path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"a": 1}


def test_write_report_creates_parent(tmp_path):
    path = tmp_path / "new" / "r.json"
    mp.write_report({"a": 1}, path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_credentials_file_permissions(tmp_path):
    f = tmp_path / "cred"
    f.write_text("123456782\npw\n")
    os.chmod(f, 0o600)
    mp.check_credentials_file(f)
    os.chmod(f, 0o400)
    mp.check_credentials_file(f)
    for mode in (0o640, 0o644, 0o604, 0o660):
        os.chmod(f, mode)
        with pytest.raises(SystemExit) as ei:
            mp.check_credentials_file(f)
        assert "chmod 600" in str(ei.value)
        assert "pw" not in str(ei.value).replace("chmod", "")
    with pytest.raises(SystemExit):
        mp.check_credentials_file(tmp_path / "missing")
    with pytest.raises(SystemExit):
        mp.check_credentials_file(tmp_path)


def test_pick_offer_earliest_clinic_or_chosen():
    c = VisitType.CLINIC
    offers = [
        offer("1-1", c, datetime(2027, 1, 20, 9, 0)),
        offer("2-2", c, datetime(2027, 1, 15, 9, 0)),
        offer("3-3", VisitType.REMOTE, datetime(2027, 1, 1, 9, 0)),
    ]
    assert mp.pick_offer(offers).doctor_id == "2-2"
    assert mp.pick_offer(offers, "1-1").doctor_id == "1-1"
    assert mp.pick_offer(offers, "3-3") is None  # remote only
    assert mp.pick_offer([]) is None


def test_parse_args_defaults_and_flags():
    base = ["--credentials-file", "c", "--specialty", "053", "--city", "5000"]
    a = mp.parse_args(base)
    assert a.headless is False and a.months == 2 and a.doctor_id is None
    assert mp.parse_args([*base, "--headless"]).headless is True
    assert mp.parse_args([*base, "--headed"]).headless is False
    assert mp.parse_args([*base, "--months", "3", "--doctor-id", "1-2"]).months == 3
    with pytest.raises(SystemExit):
        mp.parse_args([*base, "--months", "0"])
    with pytest.raises(SystemExit):
        mp.parse_args(["--credentials-file", "c"])


def test_error_entry_scrubs_message():
    exc = RuntimeError(
        "GET https://h/p?token=SECRETTOKEN&id=123456789 failed (HTTP 500) for 20270112"
    )
    entry = mp.error_entry("session", exc)
    assert entry["step"] == "session" and entry["error_class"] == "RuntimeError"
    for leaked in ("SECRETTOKEN", "123456789", "20270112"):
        assert leaked not in entry["message"]
    assert "HTTP 500" in entry["message"]
    assert len(mp.error_entry("s", RuntimeError("x" * 5000))["message"]) <= 300


def test_failing_step_keeps_masked_message_and_trace():
    rec = mp.Recorder()
    with pytest.raises(ValueError), rec.step("session") as info:
        info["trace"] = {"final": "online.maccabi4u.co.il/x"}
        raise ValueError("no data for 987654321")
    report = rec.build({})
    assert report["errors"][0]["message"] == "no data for #"
    assert report["steps"]["session"]["trace"] == {"final": "online.maccabi4u.co.il/x"}


def _o(doctor_id, summons, slot_day, visit=VisitType.CLINIC):
    o = offer(doctor_id, visit, datetime(2027, 1, slot_day, 9, 0))
    refs = {"summons_type": summons} if summons is not None else {}
    return Offer(**{**o.__dict__, "refs": refs})


def test_pick_offer_summons_filter_and_counts():
    offers = [
        _o("1-1", "3", 10),
        _o("2-2", "8", 15),
        _o("3-3", "8", 12),
        _o("4-4", None, 5),
        _o("5-5", "8", 1, VisitType.REMOTE),
        _o("6-6", "weird value!", 20),
    ]
    assert mp.pick_offer(offers).doctor_id == "4-4"
    assert mp.pick_offer(offers, summons_type="3").doctor_id == "1-1"
    assert mp.pick_offer(offers, summons_type="8").doctor_id == "3-3"  # remote 5-5 ignored
    assert mp.pick_offer(offers, doctor_id="2-2", summons_type="8").doctor_id == "2-2"
    assert mp.pick_offer(offers, doctor_id="1-1", summons_type="8") is None
    assert mp.pick_offer(offers, summons_type="99") is None
    assert mp.count_by_summons(offers) == {"3": 1, "8": 3, "unknown": 2}
    assert mp.summons_of(offers[0]) == "3"


def test_parse_args_summons_type():
    base = ["--credentials-file", "c", "--specialty", "053", "--city", "5000"]
    assert mp.parse_args(base).summons_type is None
    assert mp.parse_args([*base, "--summons-type", "3"]).summons_type == "3"


def test_summary_prints_trace_and_counts_without_values():
    from tor_finder.providers.member import PortalTrace

    t = PortalTrace()
    t.set_router(
        "https://online.maccabi4u.co.il/sonline/appointmentOrder/R?object_id=111&summon_type=3"
    )
    t.on_navigation("https://visit.maccabi4u.co.il/visit/AppointmentsOrder/123456?x=SECRETTOKEN")
    t.on_response(
        method="POST", url="https://online.maccabi4u.co.il/a/b/123456?q=SECRETTOKEN",
        status=200, content_type="text/html", resource_type="xhr",
    )  # fmt: skip
    t.finish("https://visit.maccabi4u.co.il/visit/AppointmentsOrder/123456", "T", False)
    rec = mp.Recorder()
    with rec.step("public_search") as info:
        info["offers_by_summons_type"] = {"3": 4, "8": 2}
    with pytest.raises(RuntimeError), rec.step("session") as info:
        info["trace"] = t.snapshot()
        raise RuntimeError("did not request data")
    report = json.loads(json.dumps(rec.build({})))
    text = mp.format_summary(report)
    assert "offers by summons_type: 3=4, 8=2" in text
    assert "summon_type=3" in text and "object_id=*" in text
    assert "POST online.maccabi4u.co.il/a/b/# -> 200" in text
    assert "visit.maccabi4u.co.il/visit/AppointmentsOrder/#" in text
    assert "html_where_json=True" in text and "message=did not request data" in text
    for leaked in ("SECRETTOKEN", "123456", "111"):
        assert leaked not in text and leaked not in json.dumps(report)


# ---------------------------------------------------------------------------- new flows

from tor_finder.providers.member import (
    SessionCapture,
    VisitTypesCapture,
)

LONG_LABEL = "Choose the kind of visit 0501234567 " + "x" * 80


def options_payload():
    return {
        "result": "00",
        "session_id": FAKE_SID,
        "message": ["Question for 0501234567", {"nested": FAKE_NAME}],
        "request": {
            "@type": "options",
            "options": {
                "opt": [
                    {"code": "1", "text": LONG_LABEL, "flag": True, "inner": {"a": FAKE_NAME}},
                    {"code": "22", "text": "second"},
                    "bare",
                ]
            },
            "appoint": None,
        },
    }


def test_options_info_records_question_structure_codes_and_labels():
    info = mp.options_info(options_payload())
    assert info["request_type"] == "options" and info["count"] == 3
    assert info["opt_structure"]["code"] == "str"
    assert info["opt_structure"]["inner"] == {"a": "str"}
    first = info["options"][0]
    assert first["code"] == "1" and len(first["text"]) == 60 and "0501234567" not in first["text"]
    assert "flag" not in first and "inner" not in first  # only scalar strings and numbers
    assert info["options"][1] == {"code": "#", "text": "second"}  # digit runs masked
    assert info["options"][2] == {"value": "bare"}
    assert info["messages"] == ["Question for #"]
    dumped = json.dumps(info)
    for secret in (FAKE_NAME, FAKE_SID, "0501234567"):
        assert secret not in dumped


def test_analyze_session_marks_options_and_calendar_kinds():
    out = mp.analyze_session(200, options_payload())
    assert out["session_kind"] == "options" and out["parsed"] is False
    assert out["options"]["count"] == 3
    cal = mp.analyze_session(200, session_payload())
    assert cal["session_kind"] == "calendar" and "options" not in cal


def test_flow_label():
    vt = VisitTypesCapture(url="u", status=200, payload={}, request_body={}, headers={})
    assert mp.flow_label(vt) == "picktype"

    def cap(payload):
        return SessionCapture(
            session_url="u", status=200, payload=payload, authentication="a", headers={}
        )

    assert mp.flow_label(cap(session_payload())) == "odoro-calendar"
    assert mp.flow_label(cap(options_payload())) == "odoro-options"
    assert mp.flow_label(cap({"result": "00"})) == "odoro-other"


def vt_payload():
    return {
        "visit_types_eligible": [
            {
                "code": "90797",
                "description": LONG_LABEL,
                "virtual_or_not": "1",
                "category_visit_type": 3,
                "booking_type": "0",
                "error_code": None,
                "patient_name": FAKE_NAME,
            },
            {"code": "x" * 40, "description": "p", "virtual_or_not": "0", "category_visit_type": 2},
        ],
        "visit_types_not_eligible": {"code": "7", "description": "n", "error_code": "P0"},
        "other_visit_type_without_eligibility": [],
        "general_instruction": [{"t": "a"}, {"t": "b"}],
    }


def test_analyze_visit_types_counts_items_and_no_personal_values():
    out = mp.analyze_visit_types(200, vt_payload())
    assert out["counts"] == {
        "eligible": 2, "not_eligible": 1, "other": 0, "general_instruction": 2,
    }  # fmt: skip
    first = out["items"][0]
    assert first["list"] == "eligible" and first["index"] == 0
    assert first["code"] == "90797"  # codes are kept, not digit-masked
    assert len(first["description"]) == 60 and "0501234567" not in first["description"]
    assert (first["virtual_or_not"], first["category_visit_type"]) == ("1", "3")
    assert first["booking_type"] == "0" and first["error_code"] == "null"
    assert out["items"][1]["code"] == "str"  # not code-like: only the type name
    assert out["items"][2]["list"] == "not_eligible" and out["items"][2]["error_code"] == "P0"
    assert FAKE_NAME not in json.dumps(out)
    assert mp.analyze_visit_types(200, "html")["counts"] == {}


def test_analyze_appointments_counts_per_month_and_result_code():
    payload = {
        "result_code": "00",
        "first_available_date": "2027-01-12T08:30:00",
        "appointments": {
            "appointment": [
                {"date": "2027-01-12T08:30:00", "provider_id": FAKE_SID},
                {"date": "2027-01-13T09:00:00"},
                {"date": "2027-02-03T09:00:00"},
            ]
        },
    }
    out = mp.analyze_appointments(None, 200, payload)
    assert out["query_month"] is None and out["parsed"] is True
    assert out["appointments"] == 3 and out["per_month"] == {"202701": 2, "202702": 1}
    assert out["first_available_month"] == "202701" and out["result_code"] == "00"
    assert FAKE_SID not in json.dumps(out)
    assert mp.analyze_appointments("202702", 200, payload)["query_month"] == "202702"
    assert mp.analyze_appointments("junk 12345", 200, payload)["query_month"] == "invalid"


def test_analyze_appointments_f4_and_malformed():
    f4 = mp.analyze_appointments("202703", 200, {"result_code": "F4", "appointments": None})
    assert f4["result_code"] == "F4" and f4["appointments"] == 0 and f4["per_month"] == {}
    bad = mp.analyze_appointments(None, 200, {"result_code": "weird result code!", "x": FAKE_NAME})
    assert bad["parsed"] is False and bad["result_code"] == "str"
    assert FAKE_NAME not in json.dumps(bad)


def test_guard_check_covers_appointments_builder_and_denylist():
    out = mp.check_guard()
    assert out["appointments_guard_refused"] == out["appointments_guard_of"] > 0
    assert out["denylist_refused"] == out["denylist_of"] > 0


class FakePostSession:
    def __init__(self, responses, kind="json"):
        self.responses, self.kind, self.calls, self.last_post = responses, kind, [], {}

    async def post_appointments(self, call):
        self.calls.append(call)
        self.last_post = {"status": 200, "kind": self.kind}
        if self.kind != "json":
            from tor_finder.contracts import ProviderBlockedError

            raise ProviderBlockedError("html")
        return type("R", (), {"status": 200, "payload": self.responses[call.query_month]})()


def vt_capture():
    return VisitTypesCapture(
        url="https://online.maccabi4u.co.il/x/appointments/visit_types",
        status=200,
        payload={"visit_types_eligible": [{"code": "2", "virtual_or_not": "1"}]},
        request_body={"object_type": "S", "object_id": "1", "employee_id": "2", "action_type": 1},
        headers={},
    )


async def test_read_appointments_first_call_without_month_then_pages(monkeypatch):
    monkeypatch.setattr(mp, "DIALOG_DELAY_S", 0)
    session = FakePostSession(
        {
            None: {
                "result_code": "00",
                "appointments": {"appointment": {"date": "2027-01-12T08:30:00"}},
            },
            "202702": {
                "result_code": "00",
                "appointments": {"appointment": [{"date": "2027-02-03T09:00:00"}]},
            },
            "202703": {"result_code": "F4"},
        }
    )
    info = {"calls": []}
    await mp._read_appointments(session, vt_capture(), "2", 3, info)
    assert [c.query_month for c in session.calls] == [None, "202702", "202703"]
    assert info["planned_months"] == ["202702", "202703"]
    assert [c["query_month"] for c in info["calls"]] == [None, "202702", "202703"]
    assert all(c["fetch"] == {"status": 200, "kind": "json"} for c in info["calls"])
    assert info["in_page_fetch_accepted"] is True
    assert info["calls"][2]["result_code"] == "F4"


async def test_read_appointments_records_html_rejection(monkeypatch):
    from tor_finder.contracts import ProviderBlockedError

    monkeypatch.setattr(mp, "DIALOG_DELAY_S", 0)
    session = FakePostSession({}, kind="html")
    info = {"calls": []}
    with pytest.raises(ProviderBlockedError):
        await mp._read_appointments(session, vt_capture(), "2", 3, info)
    assert info["calls"][0]["fetch"] == {"status": 200, "kind": "html"}
    assert mp._accepted(info["calls"]) is False
    assert mp._accepted([]) is False


def test_summary_prints_flow_options_dom_choice_and_fetch_state():
    report = {
        "version": 1, "all_ok": True, "elapsed_s": 1.0, "errors": [],
        "steps": {
            "session": {
                "ok": True, "elapsed_s": 1.0, "flow": "picktype",
                "counts": {"eligible": 1, "not_eligible": 0},
                "items": [mp.analyze_visit_types(200, vt_payload())["items"][0]],
                "dom": {"radiogroups": 1, "radios": [{"index": 0, "hook": "Button__ButtonPicker__0"}],
                        "continue_button": {"present": True, "class": "continueBtn"}},
            },
            "options": {"ok": True, "options": mp.options_info(options_payload())},
            "visit_type": {"ok": True, "chosen": {"code": "90797"}},
            "appointments": {
                "ok": True, "elapsed_s": 1.0, "in_page_fetch_accepted": True,
                "calls": [{"query_month": None, "http_status": 200, "appointments": 2,
                           "result_code": "00", "fetch": {"status": 200, "kind": "json"}}],
            },
        },
    }  # fmt: skip
    text = mp.format_summary(report)
    assert "flow: picktype" in text and "visit types: eligible=1" in text
    assert "code=90797" in text and "Button__ButtonPicker__0" in text
    assert "options question: type='options' count=3" in text
    assert "chosen visit type: {'code': '90797'}" in text
    assert "in-page fetch accepted: True" in text
    assert "month=None http=200" in text and "appointments=2" in text and "in_page=json/200" in text
    assert FAKE_NAME not in text


def test_guard_self_test_exercises_options_refusals():
    out = mp.check_guard()
    assert out["options_guard_refused"] == out["options_guard_of"] >= 13
    assert out["options_valid_ack_accepted"] is True


def test_options_step_entry_records_codes_masked_labels_messages_and_decision():
    payload = {
        "message": ["Bring your card 0501234567", "z" * 90],
        "request": {
            "@type": "options",
            "options": {"opt": [{"code": "1", "description": "להמשך 0501234567 " + "y" * 80}]},
        },
    }
    entry = mp.options_step_entry(payload, True, "acknowledgement")
    assert entry["count"] == 1 and entry["codes"] == ["1"] and entry["answered"] is True
    assert len(entry["labels"][0]) == 60 and "0501234567" not in entry["labels"][0]
    assert entry["messages"][0] == "Bring your card #" and len(entry["messages"][1]) == 60
    assert entry["rule"] == "acknowledgement" and entry["reason"] is None
    assert entry["fields_per_option"] == [["code", "description"]]
    refused = mp.options_step_entry(payload, False, "too-many")
    assert refused["answered"] is False and refused["rule"] is None
    assert refused["reason"] == "too-many"


def test_final_outcome():
    err = [{"step": "x", "error_class": "E", "message": ""}]
    assert mp.final_outcome({"terminal": True}, []) == "terminal-notice"
    assert mp.final_outcome({"terminal": True}, err) == "terminal-notice"
    assert mp.final_outcome({"unanswered": True}, err) == "unanswered-question"
    assert mp.final_outcome({}, err) == "error"
    assert mp.final_outcome({}, []) == "calendar"


def test_summary_prints_each_options_step_and_the_outcome():
    report = {
        "version": 1, "all_ok": True, "elapsed_s": 1.0, "errors": [],
        "meta": {"outcome": "terminal-notice"},
        "steps": {
            "odoro": {
                "ok": True, "elapsed_s": 1.0,
                "options_steps": [
                    {"count": 1, "codes": ["1"], "labels": ["להמשך"], "messages": ["bring card"],
                     "answered": True, "rule": "acknowledgement", "reason": None},
                    {"count": 1, "codes": ["1"], "labels": ["סיום"], "messages": ["done"],
                     "answered": False, "rule": None, "reason": "terminal"},
                ],
            }
        },
    }  # fmt: skip
    text = mp.format_summary(report)
    assert "outcome=terminal-notice" in text
    assert "messages=['bring card'] answered=True rule=acknowledgement" in text
    assert "answered=False rule=None reason=terminal" in text


def _o_visit(doctor_id, visit, day_):
    o = offer(doctor_id, visit, datetime(2027, 1, day_, 9, 0))
    return Offer(**{**o.__dict__, "refs": {"summons_type": "8"}})


def test_pick_offer_by_visit_type_and_parse_flag():
    offers = [
        _o_visit("1-1", VisitType.CLINIC, 10),
        _o_visit("2-2", VisitType.REMOTE, 12),
        _o_visit("3-3", VisitType.REMOTE, 11),
    ]
    assert mp.pick_offer(offers).doctor_id == "1-1"
    assert mp.pick_offer(offers, visit_type=VisitType.REMOTE).doctor_id == "3-3"
    assert mp.pick_offer(offers, "2-2", visit_type=VisitType.REMOTE).doctor_id == "2-2"
    assert mp.pick_offer(offers, "1-1", visit_type=VisitType.REMOTE) is None
    base = ["--credentials-file", "c", "--specialty", "053", "--city", "5000"]
    assert mp.parse_args(base).visit_type == "clinic"
    assert mp.parse_args([*base, "--visit-type", "remote"]).visit_type == "remote"
    with pytest.raises(SystemExit):
        mp.parse_args([*base, "--visit-type", "video"])
