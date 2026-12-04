#!/usr/bin/env python3
"""Manual probe of the Maccabi member portal flow. Run it once, as the account owner.

It learns what could not be observed in the recorded session: whether the login selectors
work, what the ``odoro/session`` and ``odoro/dialog`` responses look like, and whether the
month guard behaves. It performs exactly ONE login and ONE slot fetch, then visits the
portal's logout URL and closes the browser. It is read-only: the only ``odoro/dialog``
requests it can send are six-digit month requests built by the guarded builder in
``tor_finder.providers.member``.

The report ``har-capture/probe-report.json`` (git-ignored directory, file mode 0600)
contains structure and non-personal facts only: step outcomes, HTTP statuses, final URL
paths with digits masked, key names and value types of the responses, ``result`` codes,
``YYYYMM`` month strings, counts of days and times, timings and error classes. No names,
phone numbers, IDs, tokens, cookies or the ``authentication`` value.

The credentials file has two lines (ID number, then password) and must not be readable by
group or others (``chmod 600``).

    .venv/bin/python tools/member_probe.py --credentials-file secrets/maccabi-owner \\
        --specialty 053 --city 5000
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from tor_finder.contracts import Offer, ProviderError, VisitType
from tor_finder.providers.member import (
    AppointmentsGuardError,
    DialogCall,
    DialogGuardError,
    OptionsGuardError,
    OptionsStepError,
    PlaywrightPortal,
    RequestDeniedError,
    SessionCapture,
    VisitTypesCapture,
    advance_to_calendar,
    appointment_months_to_fetch,
    as_list,
    build_appointments_call,
    build_dialog_call,
    build_option_call,
    build_router_url,
    check_request_allowed,
    load_credentials,
    mask_digits,
    masked_path,
    months_to_fetch,
    normalize_days,
    options_items,
    parse_appointments_response,
    parse_session_response,
    scrub_message,
    select_visit_type,
    session_kind,
)
from tor_finder.providers.public import PublicProvider

REPORT_VERSION = 1
DEFAULT_REPORT = Path(__file__).resolve().parent.parent / "har-capture" / "probe-report.json"
MONTH_KEYS = ("view_month", "first_month", "last_month")
DIALOG_DELAY_S = 2.0
_MONTH_RE = re.compile(r"[0-9]{6}")
_CODE_RE = re.compile(r"[0-9A-Za-z]{1,4}")
_SCALAR_RE = re.compile(r"[0-9A-Za-z_.-]{1,12}")


# --------------------------------------------------------------------------------------
# Pure helpers (unit tested)
# --------------------------------------------------------------------------------------


def _merge(a: Any, b: Any) -> Any:
    if isinstance(a, dict) and isinstance(b, dict):
        out = dict(a)
        for k, v in b.items():
            out[k] = _merge(out[k], v) if k in out else v
        return out
    if a == b:
        return a
    if isinstance(a, str) and isinstance(b, str):
        return "|".join(sorted(set(a.split("|")) | set(b.split("|"))))
    return "mixed"


def structure_of(value: Any, depth: int = 0) -> Any:
    """Key names and value types only. Lists become ``{"__list__": n, "__item__": ...}``."""
    if isinstance(value, dict):
        if depth >= 8:
            return "dict"
        return {
            mask_digits(str(k))[:40]: structure_of(v, depth + 1)
            for k, v in list(value.items())[:80]
        }
    if isinstance(value, list):
        item: Any = None
        for entry in value[:50]:
            s = structure_of(entry, depth + 1)
            item = s if item is None else _merge(item, s)
        return {"__list__": len(value), "__item__": item}
    return "null" if value is None else type(value).__name__


def _count_days_times(payload: Any) -> dict[str, Any]:
    try:
        days = normalize_days(payload)
    except ProviderError:
        return {"parsed": False}
    return {"parsed": True, "days": len(days), "times": sum(len(t) for _, t in days)}


def _result_code(payload: Any) -> str | None:
    code = payload.get("result") if isinstance(payload, dict) else None
    return code if isinstance(code, str) and _CODE_RE.fullmatch(code) else None


def analyze_session(status: int, payload: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "http_status": status,
        "result": _result_code(payload),
        "structure": structure_of(payload),
        **_count_days_times(payload),
    }
    months = _find_months(payload)
    if months:
        out["months"] = months
    out["session_kind"] = session_kind(payload)
    if out["session_kind"] == "options":
        out["options"] = options_info(payload)
    return out


def safe_text(value: Any, limit: int = 60) -> str:
    """Interface text: digit runs masked, cut to ``limit`` characters."""
    return mask_digits(str(value))[:limit]


def safe_scalar(value: Any) -> str:
    """A short code-like scalar as text, else just its type name."""
    if value is None:
        return "null"
    text = str(value)
    return (
        text
        if isinstance(value, (str, int)) and _SCALAR_RE.fullmatch(text)
        else type(value).__name__
    )


def options_info(payload: Any) -> dict[str, Any]:
    """Structure of an Odoro options question: type, one item's keys, codes and labels."""
    request = payload.get("request") if isinstance(payload, dict) else None
    options = request.get("options") if isinstance(request, dict) else None
    raw = as_list(options.get("opt")) if isinstance(options, dict) else []
    items: list[dict[str, str]] = []
    for opt in raw[:30]:
        if isinstance(opt, dict):
            items.append(
                {
                    mask_digits(str(k))[:40]: safe_text(v)
                    for k, v in list(opt.items())[:8]
                    if isinstance(v, (str, int, float)) and not isinstance(v, bool)
                }
            )
        else:
            items.append({"value": safe_text(opt)})
    messages = payload.get("message") if isinstance(payload, dict) else None
    return {
        "request_type": safe_text(request.get("@type")) if isinstance(request, dict) else None,
        "count": len(raw),
        "opt_structure": structure_of(raw[0]) if raw else None,
        "options": items,
        "messages": [safe_text(m) for m in as_list(messages)[:10] if isinstance(m, (str, int))],
    }


def options_step_entry(payload: Any, answered: bool, outcome: str) -> dict[str, Any]:
    """One options step: count, codes, masked labels and messages, and what was decided.

    ``outcome`` is the answering rule (acknowledgement, visit-type:clinic, visit-type:remote)
    when answered, else the reason (terminal, unknown-label, too-many, limit, ...).
    """
    info = options_info(payload)
    raw = as_list(options_items(payload))
    return {
        "count": len(raw),
        "codes": [safe_scalar(o.get("code")) for o in raw if isinstance(o, dict)],
        "labels": [safe_text(o.get("description")) for o in raw if isinstance(o, dict)],
        "messages": info["messages"],
        "answered": answered,
        "rule": safe_text(outcome, 30) if answered else None,
        "reason": None if answered else safe_text(outcome, 30),
        "fields_per_option": [sorted(o) for o in info["options"]],
    }


def final_outcome(state: dict[str, bool], errors: list[dict[str, str]]) -> str:
    """calendar, terminal-notice, unanswered-question or error."""
    if state.get("terminal"):
        return "terminal-notice"
    if state.get("unanswered"):
        return "unanswered-question"
    return "error" if errors else "calendar"


def flow_label(capture: Any) -> str:
    """odoro-calendar, odoro-options, odoro-other or picktype."""
    if isinstance(capture, VisitTypesCapture):
        return "picktype"
    kind = session_kind(getattr(capture, "payload", None))
    return {"calendar": "odoro-calendar", "options": "odoro-options"}.get(kind, "odoro-other")


def analyze_visit_types(status: int, payload: Any) -> dict[str, Any]:
    """Item counts per list and per item the non-personal fields (labels masked and cut)."""
    lists = {
        "eligible": "visit_types_eligible",
        "not_eligible": "visit_types_not_eligible",
        "other": "other_visit_type_without_eligibility",
    }
    out: dict[str, Any] = {
        "http_status": status,
        "structure": structure_of(payload),
        "counts": {},
        "items": [],
    }
    if not isinstance(payload, dict):
        return out
    for label, key in lists.items():
        entries = [e for e in as_list(payload.get(key)) if isinstance(e, dict)]
        out["counts"][label] = len(entries)
        for index, item in enumerate(entries[:40]):
            out["items"].append(
                {
                    "list": label,
                    "index": index,
                    "code": safe_scalar(item.get("code")),
                    "description": safe_text(item.get("description")),
                    "virtual_or_not": safe_scalar(item.get("virtual_or_not")),
                    "category_visit_type": safe_scalar(item.get("category_visit_type")),
                    "booking_type": safe_scalar(item.get("booking_type")),
                    "error_code": safe_scalar(item.get("error_code")),
                }
            )
    out["counts"]["general_instruction"] = len(as_list(payload.get("general_instruction")))
    return out


def analyze_appointments(query_month: str | None, status: int, payload: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "query_month": query_month
        if query_month is None or _MONTH_RE.fullmatch(query_month)
        else "invalid",
        "http_status": status,
        "structure": structure_of(payload),
    }
    code = payload.get("result_code") if isinstance(payload, dict) else None
    out["result_code"] = safe_scalar(code) if code is not None else None
    try:
        data = parse_appointments_response(payload)
    except ProviderError:
        out["parsed"] = False
        return out
    per_month: dict[str, int] = {}
    for slot in data.slots:
        key = f"{slot.year:04d}{slot.month:02d}"
        per_month[key] = per_month.get(key, 0) + 1
    out.update(
        parsed=True,
        result_code=data.result_code,
        appointments=len(data.slots),
        per_month=per_month,
        first_available_month=(
            data.first_available_date[:4] + data.first_available_date[5:7]
            if data.first_available_date
            else None
        ),
    )
    return out


def _find_months(payload: Any) -> dict[str, str]:
    try:
        data = parse_session_response(payload)
    except ProviderError:
        return {}
    return {
        "view_month": data.view_month,
        "first_month": data.first_month,
        "last_month": data.last_month,
    }


def analyze_dialog(month: str, status: int, payload: Any) -> dict[str, Any]:
    return {
        "month": month if _MONTH_RE.fullmatch(month) else None,
        "http_status": status,
        "result": _result_code(payload),
        "structure": structure_of(payload),
        **_count_days_times(payload),
    }


def check_guard() -> dict[str, Any]:
    """Exercise the month guard with values that must be refused; nothing is sent."""
    dummy = SessionCapture(
        session_url="https://example.invalid/x/odoro/session",
        status=200,
        payload={"session_id": "x"},
        authentication="x",
        headers={},
    )
    refused = 0
    samples = ["202701151030", "20270115", "abcdef", "", " 202701", "202701\n"]
    for bad in samples:
        try:
            build_dialog_call(dummy, bad)
        except DialogGuardError:
            refused += 1
    try:
        build_dialog_call(dummy, "202701")
        accepted_month = True
    except DialogGuardError:
        accepted_month = False
    options_refused, options_total, options_accepted = _check_options_guard(dummy)
    vt = VisitTypesCapture(
        url="https://online.maccabi4u.co.il/x/appointments/visit_types",
        status=200,
        payload={"visit_types_eligible": [{"code": "1"}]},
        request_body={"object_type": "S", "object_id": "1", "employee_id": "2", "action_type": 1},
        headers={},
    )
    appt_bad = [("999", None), ("1", "20270115"), ("1", "2027-01"), ("1", ""), ("1", " 202701")]
    appt_refused = 0
    for visit_type, month in appt_bad:
        try:
            build_appointments_call(vt, visit_type, month)
        except AppointmentsGuardError:
            appt_refused += 1
    denied = [
        ("GET", "https://online.maccabi4u.co.il/a/appointments/provider_appointments"),
        ("POST", "https://online.maccabi4u.co.il/a/appointments/summon_appointment"),
        ("PUT", "https://online.maccabi4u.co.il/a/appointments/update_appointment"),
        ("POST", "https://online.maccabi4u.co.il/a/appointments/replace_for_different_provider"),
        ("POST", "https://online.maccabi4u.co.il/a/waiting_list/join"),
        ("POST", "https://online.maccabi4u.co.il/a/NewAppointment/Confirm"),
        ("POST", "https://evil.example/a/appointments/provider_appointments"),
    ]
    denied_refused = 0
    for method, url in denied:
        try:
            check_request_allowed(method, url)
        except RequestDeniedError:
            denied_refused += 1
    return {
        "exercised": True,
        "refused": refused,
        "of": len(samples),
        "six_digit_accepted": accepted_month,
        "options_guard_refused": options_refused,
        "options_guard_of": options_total,
        "options_valid_ack_accepted": options_accepted,
        "appointments_guard_refused": appt_refused,
        "appointments_guard_of": len(appt_bad),
        "denylist_refused": denied_refused,
        "denylist_of": len(denied),
    }


def _options_payload(items: Any, kind: str = "options") -> dict[str, Any]:
    if kind == "calendar":
        return {"session_id": "x", "request": {"appoint": {"months": {}}, "options": None}}
    return {"session_id": "x", "request": {"@type": "options", "options": {"opt": items}}}


def _check_options_guard(capture: SessionCapture) -> tuple[int, int, bool]:
    """Exercise every refusal of the options-answer builder; also valid answers."""
    ack = {"code": "1", "description": "המשך"}
    clinic = {"code": "2", "description": "תור במרפאה"}
    phone = {"code": "1", "description": "תור טלפוני"}
    C, R = VisitType.CLINIC, VisitType.REMOTE
    cases: list[tuple[Any, int, Any, VisitType | None]] = [
        (_options_payload([ack, {"code": "2", "description": "המשך"}]), 0, "1", C),  # ack among 2
        (_options_payload([{"code": "1", "description": "something else"}]), 0, "1", C),  # label
        (_options_payload([ack]), 0, "2", C),  # code not offered
        (_options_payload([{"code": "123", "description": "המשך"}]), 0, "123", C),  # three digits
        (_options_payload([ack]), 0, "x1", C),  # not digits
        (_options_payload([], "calendar"), 0, "1", C),  # previous response was a calendar
        (_options_payload([ack]), 3, "1", C),  # per-session limit
        (_options_payload([]), 0, "1", C),  # no option at all
        (_options_payload([{"code": "1", "description": "סיום"}]), 0, "1", C),  # terminal notice
        (_options_payload([clinic, {"code": "1", "description": "other"}]), 0, "2", C),  # unknown
        (_options_payload([clinic, phone]), 0, "1", C),  # wrong code for the wanted type
        (_options_payload([clinic, phone]), 0, "2", None),  # no wanted type
        (_options_payload([clinic, {"code": "3", "description": "תור במרפאה"}]), 0, "2", C),  # dup
        (_options_payload([clinic, ack]), 0, "2", C),  # acknowledgement inside a question
        (
            _options_payload([{"code": str(i), "description": "תור במרפאה"} for i in range(1, 6)]),
            0,
            "1",
            C,
        ),
        (_options_payload([clinic, clinic | {"code": "4", "description": "תור פרטי"}]), 0, "2", C),
    ]
    refused = 0
    for previous, answered, code, wanted in cases:
        try:
            build_option_call(capture, previous, answered, code, wanted)
        except OptionsGuardError:
            refused += 1
    for bad in ("202701151030", "20270115", "123", "", " 1"):
        try:
            DialogCall(
                url="https://online.maccabi4u.co.il/x/odoro/dialog",
                headers={},
                session_id="x",
                authentication="x",
                option_code=bad,
            )
        except DialogGuardError:
            refused += 1
    accepted = True
    for previous, code, wanted in (
        (_options_payload([ack]), "1", None),
        (_options_payload([clinic, phone]), "2", C),
        (_options_payload([clinic, phone]), "1", R),
    ):
        try:
            build_option_call(capture, previous, 0, code, wanted)
        except OptionsGuardError:
            accepted = False
    return refused, len(cases) + 5, accepted


def error_entry(step: str, exc: BaseException) -> dict[str, str]:
    """Step, class and a scrubbed message (query strings dropped, digit runs masked)."""
    return {"step": step, "error_class": type(exc).__name__, "message": scrub_message(str(exc))}


class Recorder:
    """Collects step outcomes: ok flag, elapsed seconds, error class (never the message)."""

    def __init__(self) -> None:
        self.steps: dict[str, dict[str, Any]] = {}
        self.errors: list[dict[str, str]] = []
        self.started = time.monotonic()

    @contextmanager
    def step(self, name: str) -> Iterator[dict[str, Any]]:
        info: dict[str, Any] = {"ok": False}
        self.steps[name] = info
        t0 = time.monotonic()
        try:
            yield info
            info["ok"] = True
        except BaseException as exc:
            self.errors.append(error_entry(name, exc))
            raise
        finally:
            info["elapsed_s"] = round(time.monotonic() - t0, 2)

    def build(self, meta: dict[str, Any]) -> dict[str, Any]:
        return build_report(self.steps, self.errors, meta, time.monotonic() - self.started)


def build_report(
    steps: dict[str, dict[str, Any]],
    errors: list[dict[str, str]],
    meta: dict[str, Any],
    elapsed: float,
) -> dict[str, Any]:
    return {
        "version": REPORT_VERSION,
        "generated_at": datetime.now(ZoneInfo("Asia/Jerusalem")).isoformat(timespec="seconds"),
        "meta": meta,
        "steps": steps,
        "errors": errors,
        "all_ok": bool(steps) and not errors and all(s.get("ok") for s in steps.values()),
        "elapsed_s": round(elapsed, 2),
    }


def format_summary(report: dict[str, Any]) -> str:
    outcome = report.get("meta", {}).get("outcome")
    lines = [
        f"probe report v{report['version']}  all_ok={report['all_ok']}"
        + (f"  outcome={outcome}" if outcome else "")
    ]
    for name, info in report["steps"].items():
        extra = {
            k: v
            for k, v in info.items()
            if k not in ("ok", "elapsed_s", "structure", "calls")
            and not isinstance(v, (dict, list))
        }
        lines.append(
            f"  {name:<14} {'ok  ' if info.get('ok') else 'FAIL'} {info.get('elapsed_s', '?')}s "
            + " ".join(f"{k}={v}" for k, v in extra.items())
        )
        if "offers_by_summons_type" in info:
            counts = info["offers_by_summons_type"]
            lines.append(
                "    offers by summons_type: " + ", ".join(f"{k}={v}" for k, v in counts.items())
            )
        lines.extend(_format_trace(info.get("trace")))
        lines.extend(_format_extras(info))
        for call in info.get("calls", []):
            month = call.get("month", call.get("query_month"))
            line = (
                f"    month={month} http={call.get('http_status')} "
                f"days={call.get('days')} times={call.get('times')}"
            )
            if "appointments" in call:
                line += f" appointments={call['appointments']} result={call.get('result_code')}"
            if call.get("fetch"):
                line += f" in_page={call['fetch'].get('kind')}/{call['fetch'].get('status')}"
            lines.append(line)
    for err in report["errors"]:
        lines.append(
            f"  error: step={err['step']} class={err['error_class']} message={err.get('message', '')}"
        )
    lines.append(f"  total {report['elapsed_s']}s")
    return "\n".join(lines)


def _format_extras(info: dict[str, Any]) -> list[str]:
    out: list[str] = []
    if info.get("flow"):
        out.append(f"    flow: {info['flow']}")
    if info.get("counts"):
        out.append("    visit types: " + ", ".join(f"{k}={v}" for k, v in info["counts"].items()))
    for item in info.get("items", []):
        out.append(
            f"      [{item['list']}#{item['index']}] code={item['code']} "
            f"virtual={item['virtual_or_not']} category={item['category_visit_type']} "
            f"booking={item['booking_type']} error={item['error_code']} "
            f"label={item['description']!r}"
        )
    if info.get("chosen"):
        out.append(f"    chosen visit type: {info['chosen']}")
    opts = info.get("options")
    if opts:
        out.append(f"    options question: type={opts['request_type']!r} count={opts['count']}")
        out.extend(f"      option: {o}" for o in opts["options"])
        out.extend(f"      message: {m!r}" for m in opts["messages"])
    dom = info.get("dom")
    if dom:
        out.append(
            f"    dom: radiogroups={dom.get('radiogroups')} radios={dom.get('radios')} "
            f"continue={dom.get('continue_button')}"
        )
    for step in info.get("options_steps", []):
        out.append(
            f"    options step: count={step['count']} codes={step['codes']} "
            f"labels={step['labels']} messages={step.get('messages')} "
            f"answered={step['answered']} rule={step.get('rule')} reason={step['reason']}"
        )
    if "in_page_fetch_accepted" in info:
        out.append(f"    in-page fetch accepted: {info['in_page_fetch_accepted']}")
    return out


def _format_trace(trace: dict[str, Any] | None) -> list[str]:
    if not trace:
        return []
    out = [
        f"    router: {trace.get('router')}",
        f"    navigations: {' -> '.join(trace.get('navigations', []))}",
        (
            f"    final: {trace.get('final')}  title: {trace.get('title')!r}  "
            f"block_suspected={trace.get('block_suspected')}  "
            f"html_where_json={trace.get('html_where_json')}"
        ),
    ]
    for r in trace.get("requests", []):
        out.append(f"    {r['method']} {r['host']}{r['path']} -> {r['status']}")
    if trace.get("requests_dropped"):
        out.append(f"    (+{trace['requests_dropped']} requests not listed)")
    for o in trace.get("odoro", []):
        out.append(f"    odoro {o['path']} -> {o['status']} {o['structure']}")
    return out


def write_report(report: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, sort_keys=True)
            fh.write("\n")
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def check_credentials_file(path: Path) -> None:
    """Refuse a missing file or one readable/writable by group or others."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        raise SystemExit(f"credentials file not found: {path}") from None
    if not stat.S_ISREG(mode):
        raise SystemExit(f"credentials file is not a regular file: {path}")
    if mode & 0o077:
        raise SystemExit(
            f"credentials file {path} is accessible by others "
            f"(mode {stat.S_IMODE(mode):04o}); run: chmod 600 {path}"
        )


def summons_of(offer: Offer) -> str:
    """The offer's ``summons_type`` as a short safe code, or ``unknown``."""
    value = offer.refs.get("summons_type", "")
    return value if _CODE_RE.fullmatch(value) else "unknown"


def count_by_summons(offers: list[Offer]) -> dict[str, int]:
    """Number of offers per ``summons_type`` in the public search result."""
    counts: dict[str, int] = {}
    for o in offers:
        key = summons_of(o)
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def pick_offer(
    offers: list[Offer],
    doctor_id: str | None = None,
    summons_type: str | None = None,
    visit_type: VisitType = VisitType.CLINIC,
) -> Offer | None:
    """The offer of ``visit_type`` with the earliest slot, optionally of one doctor or type."""
    pool = [o for o in offers if o.visit_type is visit_type and o.slots]
    if doctor_id is not None:
        pool = [o for o in pool if o.doctor_id == doctor_id]
    if summons_type is not None:
        pool = [o for o in pool if o.refs.get("summons_type") == summons_type]
    return min(pool, key=lambda o: o.slots[0], default=None)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--credentials-file", type=Path, required=True)
    ap.add_argument("--specialty", required=True, help="public directory specialty code")
    ap.add_argument("--city", required=True, help="public directory city code")
    ap.add_argument("--doctor-id", help="EMPLOYEE-POSITION from the public search results")
    ap.add_argument(
        "--summons-type",
        help="only consider doctors with this summons_type (e.g. 3 or 8); the type is printed",
    )
    ap.add_argument(
        "--visit-type",
        choices=[v.value for v in VisitType],
        default=VisitType.CLINIC.value,
        help="which branch to probe: clinic (default) or remote (phone)",
    )
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--headless", dest="headless", action="store_true")
    mode.add_argument("--headed", dest="headless", action="store_false")
    ap.set_defaults(headless=False)
    ap.add_argument("--months", type=int, default=2, help="total months to read (default 2)")
    ap.add_argument("--report", type=Path, default=DEFAULT_REPORT, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.months < 1:
        ap.error("--months must be at least 1")
    return args


# --------------------------------------------------------------------------------------
# The live run (needs a browser and the owner's credentials; not unit tested)
# --------------------------------------------------------------------------------------


async def run_probe(args: argparse.Namespace) -> dict[str, Any]:
    rec = Recorder()
    meta: dict[str, Any] = {
        "headless": args.headless,
        "months_cap": args.months,
        "visit_type": args.visit_type,
    }
    state: dict[str, bool] = {}
    portal: PlaywrightPortal | None = None
    session = None
    try:
        with rec.step("guard") as info:
            info.update(check_guard())

        with rec.step("credentials"):
            creds = load_credentials(args.credentials_file.parent, args.credentials_file.name)

        with rec.step("public_search") as info:
            provider = PublicProvider()
            try:
                offers = await provider.search(args.specialty, args.city)
            finally:
                await provider.aclose()
            wanted = VisitType(args.visit_type)
            offer = pick_offer(offers, args.doctor_id, args.summons_type, wanted)
            info["offers"] = len(offers)
            info["offers_by_summons_type"] = count_by_summons(offers)
            if offer is None:
                raise ProviderError(f"no matching {wanted.value} offer")
            router_url = build_router_url(
                offer.refs, datetime.now(ZoneInfo("Asia/Jerusalem")).replace(tzinfo=None)
            )
            info["refs_present"] = sorted(offer.refs)
            info["chosen_summons_type"] = summons_of(offer)
            info["chosen_object_type"] = offer.refs.get("object_type", "unknown")
            print(
                f"chosen doctor: summons_type={info['chosen_summons_type']} "
                f"object_type={info['chosen_object_type']}"
            )

        portal = PlaywrightPortal(headless=args.headless)
        session = await portal.new_session()
        with rec.step("login") as info:
            try:
                await session.login(creds)
            finally:
                del creds
                info["http"] = [
                    {"path": p, "status": s} for p, s in getattr(session, "login_trace", [])
                ]
                info["final_path"] = masked_path(getattr(session, "landing_url", "") or "")

        with rec.step("session") as info:
            try:
                capture = await session.fetch_session(router_url)
            finally:
                trace = getattr(session, "last_trace", None)
                if trace is not None:
                    info["trace"] = trace.snapshot()
            flow = meta["flow"] = info["flow"] = flow_label(capture)
            if isinstance(capture, VisitTypesCapture):
                info.update(analyze_visit_types(capture.status, capture.payload))
                info["dom"] = await session.dom_facts()
            else:
                info.update(analyze_session(capture.status, capture.payload))

        if flow == "picktype":
            with rec.step("visit_type") as info:
                choice = select_visit_type(capture.payload, wanted)
                if choice is None:
                    raise ProviderError("no phone visit type among the eligible ones")
                info["chosen"] = {
                    "code": safe_scalar(choice.code),
                    "index_in_eligible": choice.index,
                    "category_visit_type": choice.category_visit_type,
                    "virtual_or_not": safe_scalar(choice.virtual_or_not),
                }
            with rec.step("appointments") as info:
                info["calls"] = []
                await _read_appointments(session, capture, choice.code, args.months, info)
        else:
            with rec.step("odoro") as info:
                info["options_steps"] = []

                def on_options(payload: Any, answered: bool, outcome: str) -> None:
                    info["options_steps"].append(options_step_entry(payload, answered, outcome))

                try:
                    result = await advance_to_calendar(session, capture, wanted, on_options)
                except OptionsStepError:
                    state["unanswered"] = True
                    raise
                finally:
                    if info["options_steps"]:
                        meta["flow"] = "odoro-options"  # stays when any options step occurred
                info["result"] = result.kind
                info["asked_visit_type"] = result.asked_visit_type
                if result.kind == "terminal":
                    state["terminal"] = True
                    info["note"] = "terminal notice: no details; the provider returns no slots"
                elif result.kind == "wanted-missing":
                    state["unanswered"] = True
                    info["note"] = "the wanted visit type is not offered; nothing answered"
                    rec.errors.append(
                        {
                            "step": "odoro",
                            "error_class": "UnansweredQuestion",
                            "message": "wanted-missing",
                        }
                    )
                elif wanted is VisitType.REMOTE and not result.asked_visit_type:
                    info["note"] = "calendar without a visit-type question: not attributable"
            if result.kind == "calendar":
                capture, data = result.capture, result.data
                with rec.step("dialog") as info:
                    months = months_to_fetch(
                        data.view_month, data.first_month, data.last_month, args.months
                    )
                    info["planned_months"] = months
                    info["calls"] = []
                    info["calendar_slots_in_session_response"] = len(data.slots)
                    for month in months:
                        await asyncio.sleep(DIALOG_DELAY_S)
                        call = build_dialog_call(capture, month)  # guarded: six-digit months only
                        entry: dict[str, Any] = {"month": month, "fetch": {}}
                        info["calls"].append(entry)
                        try:
                            response = await session.post_dialog(call)
                        finally:
                            entry["fetch"] = dict(getattr(session, "last_post", {}))
                        entry.update(analyze_dialog(month, response.status, response.payload))
                    info["in_page_fetch_accepted"] = _accepted(info["calls"])
    except Exception as exc:  # noqa: BLE001 - already recorded by the failing step
        if not rec.errors:
            rec.errors.append(error_entry("setup", exc))
    finally:
        if session is not None:
            if rec.steps.get("login", {}).get("ok"):
                with _logout_step(rec) as info:
                    info["http_status"] = await session.logout()
            await session.close()
        if portal is not None:
            await portal.aclose()
    meta["outcome"] = final_outcome(state, rec.errors)
    return rec.build(meta)


def _accepted(calls: list[dict[str, Any]]) -> bool:
    """True when every in-page fetch returned JSON with a non-error status."""
    return bool(calls) and all(
        c.get("fetch", {}).get("kind") == "json" and (c["fetch"].get("status") or 999) < 400
        for c in calls
    )


async def _read_appointments(
    session: Any, capture: VisitTypesCapture, code: str, cap: int, info: dict[str, Any]
) -> None:
    """First call without a month (as the page does), then later months, recording each."""
    month: str | None = None
    pending: list[str | None] = [None]
    first = None
    while pending:
        month = pending.pop(0)
        if month is not None:
            await asyncio.sleep(DIALOG_DELAY_S)
        call = build_appointments_call(capture, code, month)  # guarded builder
        entry: dict[str, Any] = {"query_month": month, "fetch": {}}
        info["calls"].append(entry)
        try:
            response = await session.post_appointments(call)
        finally:
            entry["fetch"] = dict(getattr(session, "last_post", {}))
        entry.update(analyze_appointments(month, response.status, response.payload))
        if first is None:
            first = parse_appointments_response(response.payload)
            pending = list(appointment_months_to_fetch(first, cap))
            info["planned_months"] = [m for m in pending]
    info["in_page_fetch_accepted"] = _accepted(info["calls"])


@contextmanager
def _logout_step(rec: Recorder) -> Iterator[dict[str, Any]]:
    """Logout is best effort: a failure is recorded but never raised."""
    with contextlib.suppress(Exception), rec.step("logout") as info:  # error recorded by step
        yield info


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    check_credentials_file(args.credentials_file)
    report = asyncio.run(run_probe(args))
    write_report(report, args.report)
    print(format_summary(report))
    print(f"report written to {args.report} (mode 0600)")
    return 0 if report["all_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
