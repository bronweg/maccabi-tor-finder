"""FastAPI web layer: server-rendered pages over the core ``Service``.

There is no authentication by design; the app is meant for the home LAN only.
All state-changing routes are POST and protected by a same-origin check.

Every user-visible string comes from the ``web`` catalogues (see
``tor_finder.i18n``) through the ``t()`` function available in templates.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from tor_finder.contracts import City, Notifier
from tor_finder.core.messages import day_groups, render_test_notification
from tor_finder.core.models import (
    DEFAULT_INTERVAL_MINUTES,
    HYBRID_PROVIDER,
    MIN_INTERVAL_MINUTES,
    PUBLIC_PROVIDER,
    ChannelKind,
    WatchVisitType,
)
from tor_finder.core.service import (
    FINDING_STATES,
    NotFoundError,
    Service,
    ServiceError,
    ValidationError,
    WatchData,
)
from tor_finder.i18n import (
    DEFAULT_LANGUAGE,
    LANGUAGES,
    text_direction,
    translate,
)
from tor_finder.web import security

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent
DASHBOARD_FINDINGS = 15
FINDINGS_LIMIT = 200
NAMESPACE = "web"

NOTICE_KEYS = frozenset(
    {
        "watch_created",
        "watch_saved",
        "watch_deleted",
        "watch_enabled",
        "watch_disabled",
        "watch_reset",
    "cred_saved",
    "cred_removed",
    "login_ok",
    "login_failed",
    "login_busy",
    "login_error",
        "run_ok",
        "run_failed",
        "profile_created",
        "profile_saved",
        "profile_deleted",
        "member_reset",
        "dest_added",
        "dest_removed",
        "dest_enabled",
        "dest_disabled",
        "tg_pending",
        "test_ok",
        "test_failed",
        "test_unconfigured",
    }
)
# reason the credentials form is unavailable -> catalogue key (literal keys: see the key test)
CRED_BLOCK_KEYS = {
    security.REASON_OFF: "error.cred_off",
    security.REASON_UNWRITABLE: "error.cred_unwritable",
    security.REASON_PROXY: "error.cred_proxy",
    security.REASON_HTTP: "error.cred_http",
}
# service message -> catalogue key for the "add destination" form (literal keys: key test)
DESTINATION_ERRORS = (
    (re.compile(r"invalid email address"), "error.dest_email"),
    (re.compile(r"invalid telegram chat id"), "error.dest_telegram"),
    (re.compile(r"destination already exists"), "error.dest_duplicate"),
    (re.compile(r"target must not be empty"), "error.dest_empty"),
    (re.compile(r"unknown channel kind"), "error.dest_kind"),
)
LANG_COOKIE = "lang"
LANG_COOKIE_MAX_AGE = 365 * 24 * 3600
# (pattern in the English service message, catalogue key)
SERVICE_ERRORS = (
    (re.compile(r"hybrid mode requires"), "svc.hybrid_no_secret"),
    (re.compile(r"hybrid mode is not available"), "svc.hybrid_unavailable"),
    (re.compile(r"interval must be at least"), "svc.interval_min"),
    (re.compile(r"at least one city"), "svc.city_required"),
    (re.compile(r"duplicate city"), "svc.city_duplicate"),
    (re.compile(r"unknown channel kind"), "svc.unknown_kind"),
    (re.compile(r"unknown visit type"), "svc.unknown_visit"),
    (re.compile(r"unknown provider"), "svc.unknown_provider"),
    (re.compile(r"unknown language"), "error.language_invalid"),
    (re.compile(r"must not be empty"), "svc.empty"),
    (re.compile(r"not found"), "svc.not_found"),
)


def format_dt(value: datetime | None) -> str:
    return value.strftime("%d.%m.%Y %H:%M") if value else "—"


def format_date(value: date | None) -> str:
    return value.strftime("%d.%m.%Y") if value else "—"


def format_slot_days(values: Any) -> list[tuple[str, str]]:
    """Stored ISO slots as ``[("05.12.2026", "09:00, 10:30"), ...]``; bad entries are skipped."""
    slots: list[datetime] = []
    for value in values or ():
        try:
            slots.append(datetime.fromisoformat(str(value)))
        except ValueError:
            continue
    return [(day, ", ".join(times)) for day, times in day_groups(slots)]


def format_hm(value: datetime | None, today: date) -> str:
    """HH:MM for a time of today, ``DD.MM HH:MM`` for an older one (a stale "confirmed" time)."""
    if not value:
        return "—"
    return value.strftime("%H:%M" if value.date() == today else "%d.%m %H:%M")


def safe_https(url: str | None) -> bool:
    return bool(url) and url.startswith("https://") and not any(c.isspace() for c in url)  # type: ignore[union-attr]


def is_local_path(target: str | None) -> bool:
    """True only for a plain local path such as ``/watches``; never ``//host`` or a URL."""
    if not target or not target.startswith("/") or target.startswith(("//", "/\\")):
        return False
    if any(ord(c) < 32 or c == "\\" for c in target):
        return False
    parsed = urlparse(target)
    return not parsed.scheme and not parsed.netloc


def pick_language(request: Request) -> str:
    """Cookie first, then ``Accept-Language``, then the default language."""
    cookie = request.cookies.get(LANG_COOKIE)
    if cookie in LANGUAGES:
        return cookie
    candidates: list[tuple[float, int, str]] = []
    for index, part in enumerate(request.headers.get("accept-language", "").split(",")):
        tag, _, params = part.partition(";")
        quality = 1.0
        match = re.search(r"q\s*=\s*([0-9.]+)", params)
        if match:
            try:
                quality = float(match.group(1))
            except ValueError:
                quality = 0.0
        base = tag.strip().lower().replace("_", "-").split("-", 1)[0]
        if base in LANGUAGES and quality > 0:
            candidates.append((-quality, index, base))
    return min(candidates)[2] if candidates else DEFAULT_LANGUAGE


def service_error_text(exc: Exception, t: Any) -> str:
    """Localised text for a service error; the raw English text is the last resort."""
    text = str(exc)
    for pattern, key in SERVICE_ERRORS:
        if pattern.search(text):
            return t(key, min=MIN_INTERVAL_MINUTES)
    return t("error.generic", detail=text)


@dataclass
class WatchForm:
    """Raw (string) state of the watch form, used to refill it after an error."""

    profile_id: str = ""
    specialty_code: str = ""
    cities: list[dict[str, str]] = field(default_factory=list)
    visit_type: str = WatchVisitType.ANY.value
    not_later_than: str = ""
    interval_minutes: str = str(DEFAULT_INTERVAL_MINUTES)
    provider: str = PUBLIC_PROVIDER
    enabled: bool = True


def create_app(
    service: Service,
    notifiers: Mapping[str, Notifier] | None = None,
    *,
    lifespan: Any = None,
    telegram_linker: Any = None,
    credentials_form: str = security.FORM_HTTPS,
    trusted_proxies: tuple[security.IPNetwork, ...] = (),
) -> FastAPI:
    """Build the app. ``notifiers`` (by kind) is used for the test button and hints.

    ``credentials_form`` is ``off``, ``https`` or ``insecure`` (see README, "Credentials");
    ``trusted_proxies`` are the peers whose ``X-Forwarded-*`` headers are believed.
    """
    notifiers = dict(notifiers or {})
    if credentials_form not in security.FORM_MODES:
        raise ValueError(f"unknown credentials form mode {credentials_form!r}")
    app = FastAPI(
        title="Maccabi Tor Finder",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    templates = Jinja2Templates(directory=BASE_DIR / "templates")
    env = templates.env
    env.autoescape = True
    env.filters["dt"] = format_dt
    env.filters["d"] = format_date
    env.filters["slot_days"] = format_slot_days
    env.filters["hm"] = lambda value: format_hm(value, service.now().date())
    env.globals.update(
        safe_https=safe_https,
        min_interval=MIN_INTERVAL_MINUTES,
        configured_kinds=sorted(notifiers),
        all_kinds=[k.value for k in ChannelKind],
        languages=LANGUAGES,
        hybrid_provider=HYBRID_PROVIDER,
    )

    def translator(lang: str) -> Any:
        def t(key: str, /, **params: object) -> str:
            return translate(NAMESPACE, lang, key, **params)

        return t

    def request_t(request: Request) -> Any:
        return translator(pick_language(request))

    def switch_target(request: Request) -> str:
        """Local GET page to return to after a language switch."""
        if request.method == "GET":
            return request.url.path
        first = request.url.path.strip("/").split("/", 1)[0]
        return f"/{first}" if first in {"watches", "profiles", "findings"} else "/"

    def render(request: Request, name: str, status_code: int = 200, **context: Any) -> HTMLResponse:
        lang = pick_language(request)
        t = translator(lang)
        key = request.query_params.get("notice", "")
        notice = None
        if key in NOTICE_KEYS:
            count = request.query_params.get("new", "0")
            notice = t(f"notice.{key}", count=count if count.isdigit() else "0")
        context.setdefault("notice", notice)
        context.setdefault("error", None)
        context.update(
            path=request.url.path,
            lang=lang,
            dir=text_direction(lang),
            t=t,
            next_url=switch_target(request),
        )
        return templates.TemplateResponse(request, name, context, status_code=status_code)

    def redirect(url: str, notice: str | None = None, **params: Any) -> RedirectResponse:
        query = {k: v for k, v in {"notice": notice, **params}.items() if v is not None}
        if query:
            url = f"{url}?{urlencode(query)}"
        return RedirectResponse(url, status_code=303)

    # ---------------------------------------------------------- middleware

    def peer_of(request: Request) -> str | None:
        return request.client.host if request.client else None

    @app.middleware("http")
    async def same_origin_check(request: Request, call_next: Any) -> Response:
        response: Response | None = None
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin is not None:
                host = security.request_host(request.headers, peer_of(request), trusted_proxies)
                if urlparse(origin).netloc != host:
                    logger.warning("rejected cross-origin POST to %s", request.url.path)
                    response = JSONResponse(
                        {"detail": request_t(request)("error.cross_origin")}, status_code=403
                    )
        if response is None:
            response = await call_next(request)
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.path.startswith("/profiles"):  # credentials are handled on these pages
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(NotFoundError)
    async def _not_found(request: Request, exc: NotFoundError) -> HTMLResponse:
        return render(
            request, "error.html", 404, message=request_t(request)("error.not_found_page")
        )

    @app.exception_handler(ServiceError)
    async def _service_error(request: Request, exc: ServiceError) -> HTMLResponse:
        return render(
            request, "error.html", 400, message=service_error_text(exc, request_t(request))
        )

    # ------------------------------------------------------------ language

    @app.post("/language")
    async def set_language(request: Request) -> Response:
        raw = await request.form()
        lang = str(raw.get("lang", ""))
        target = str(raw.get("next", ""))
        response = RedirectResponse(target if is_local_path(target) else "/", status_code=303)
        if lang in LANGUAGES:
            response.set_cookie(
                LANG_COOKIE,
                lang,
                max_age=LANG_COOKIE_MAX_AGE,
                samesite="lax",
                httponly=True,
                path="/",
            )
        return response

    # ------------------------------------------------------------- helpers

    async def catalogue(t: Any) -> tuple[list[City], list[Any], str | None]:
        try:
            cities = await service.get_cities()
            specialties = await service.get_specialties()
        except Exception as exc:  # noqa: BLE001 - shown to the user, never a 500
            logger.warning("catalogue unavailable (%s)", type(exc).__name__)
            return [], [], t("error.catalogue")
        return cities, specialties, None

    def secret_status(profiles: Any) -> dict[int, bool]:
        """Per profile: a secret name is stored and its credentials file exists."""
        return {p.id: service.credentials_file_exists(p.credentials_secret) for p in profiles}

    def cred_block(request: Request) -> str | None:
        return security.credentials_form_block(
            credentials_form,
            request.headers,
            peer_of(request),
            trusted_proxies,
            service.credentials_writable(),
        )

    def profiles_context(
        request: Request, open_form: int | None = None, open_dest: int | None = None
    ) -> dict[str, Any]:
        profiles = service.list_profiles()
        block = cred_block(request)
        plain_http = security.request_scheme(
            request.headers, peer_of(request), trusted_proxies
        ) != "https"
        return {
            "profiles": profiles,
            "secret_ok": secret_status(profiles),
            "states": {p.id: service.credentials_state(p) for p in profiles},
            "cred_allowed": block is None,
            "cred_unavailable": request_t(request)(CRED_BLOCK_KEYS[block]) if block else None,
            "cred_warning": block is None and credentials_form == security.FORM_INSECURE and plain_http,
            "can_test": service.can_verify_login(),
            "open_form": open_form,
            "open_dest": open_dest,
            "dest_counts": service.enabled_destination_counts(),
            "tg_available": telegram_linker is not None,
            "tg_offers": {
                p.id: telegram_linker.offer_for(p.id) for p in profiles
            }
            if telegram_linker is not None
            else {},
            "tg_linked": {
                p.id: telegram_linker.recently_linked(p.id) for p in profiles
            }
            if telegram_linker is not None
            else {},
            "tg_conflict": bool(telegram_linker and telegram_linker.conflict),
            "ui_language": pick_language(request),
        }

    def watch_form_from(watch: Any) -> WatchForm:
        return WatchForm(
            profile_id=str(watch.profile_id),
            specialty_code=watch.specialty_code,
            cities=[dict(c) for c in watch.cities],
            visit_type=watch.visit_type,
            not_later_than=watch.not_later_than.isoformat() if watch.not_later_than else "",
            interval_minutes=str(watch.interval_minutes),
            provider=watch.provider,
            enabled=watch.enabled,
        )

    async def render_watch_form(
        request: Request,
        form: WatchForm,
        *,
        watch: Any = None,
        error: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        cities, specialties, catalogue_error = await catalogue(request_t(request))
        profiles = service.list_profiles()
        detail_available = service.detail_available()
        secret_ok = secret_status(profiles)
        selected_has_secret = any(
            str(p.id) == form.profile_id and secret_ok[p.id] for p in profiles
        )
        specialty_options = [(s.code, s.name) for s in specialties]
        if watch is not None and not any(c == watch.specialty_code for c, _ in specialty_options):
            specialty_options.insert(0, (watch.specialty_code, watch.specialty_name))
        return render(
            request,
            "watch_form.html",
            status_code,
            form=form,
            watch=watch,
            error=error,
            profiles=profiles,
            secret_ok=secret_ok,
            dest_counts=service.enabled_destination_counts(),
            hybrid_available=detail_available,
            hybrid_ok=detail_available and selected_has_secret,
            cities=cities,
            specialties=specialty_options,
            catalogue_error=catalogue_error,
        )

    async def parse_watch_form(request: Request, existing: Any = None) -> tuple[WatchForm, Any]:
        """Return the raw form and either WatchData or a localised error message."""
        t = request_t(request)
        raw = await request.form()
        form = WatchForm(
            profile_id=str(raw.get("profile_id", "")).strip(),
            specialty_code=str(raw.get("specialty_code", "")).strip(),
            visit_type=str(raw.get("visit_type", WatchVisitType.ANY.value)),
            not_later_than=str(raw.get("not_later_than", "")).strip(),
            interval_minutes=str(raw.get("interval_minutes", "")).strip(),
            provider=str(raw.get("provider", PUBLIC_PROVIDER)),
            enabled=raw.get("enabled") is not None,
        )
        known_names: dict[str, str] = {}
        specialty_names: dict[str, str] = {}
        if existing is not None:
            known_names.update({c["code"]: c["name"] for c in existing.cities})
            specialty_names[existing.specialty_code] = existing.specialty_name
        try:
            cities = await service.get_cities()
            known_names.update({c.code: c.name for c in cities})
            specialty_names.update({s.code: s.name for s in await service.get_specialties()})
        except Exception:  # noqa: BLE001 - fall back to names already stored on the watch
            logger.warning("catalogue unavailable while saving a watch")
        codes = list(dict.fromkeys(str(v) for v in raw.getlist("city") if str(v).strip()))
        form.cities = [{"code": c, "name": known_names.get(c, c)} for c in codes]

        if not form.profile_id.isdigit():
            return form, t("error.profile_required")
        if form.specialty_code not in specialty_names:
            return form, t("error.specialty_required")
        if not codes:
            return form, t("error.city_required")
        if any(c not in known_names for c in codes):
            return form, t("error.city_unknown")
        try:
            interval = int(form.interval_minutes)
        except ValueError:
            return form, t("error.interval_number")
        if interval < MIN_INTERVAL_MINUTES:
            return form, t("error.interval_min", min=MIN_INTERVAL_MINUTES)
        not_later: date | None = None
        if form.not_later_than:
            try:
                not_later = date.fromisoformat(form.not_later_than)
            except ValueError:
                return form, t("error.date_invalid")
        if form.visit_type not in {v.value for v in WatchVisitType}:
            return form, t("error.visit_invalid")
        data = WatchData(
            profile_id=int(form.profile_id),
            specialty_code=form.specialty_code,
            specialty_name=specialty_names[form.specialty_code],
            cities=[City(c, known_names[c]) for c in codes],
            visit_type=form.visit_type,
            not_later_than=not_later,
            interval_minutes=interval,
            provider=form.provider,  # validated by the service
            enabled=form.enabled,
        )
        return form, data

    def watch_labels() -> dict[int, str]:
        return {w.id: f"{w.profile.name}: {w.specialty_name}" for w in service.list_watches()}

    # -------------------------------------------------------------- health

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        try:
            service.list_profiles()
        except Exception:  # noqa: BLE001
            return JSONResponse({"status": "error", "db": False}, status_code=503)
        return JSONResponse({"status": "ok", "db": True, "notifiers": sorted(notifiers)})

    # ----------------------------------------------------------- dashboard

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request) -> HTMLResponse:
        return render(
            request,
            "dashboard.html",
            watches=service.list_watches(),
            dest_counts=service.enabled_destination_counts(),
            findings=service.list_findings(limit=DASHBOARD_FINDINGS, state="open"),
            labels=watch_labels(),
        )

    @app.get("/findings", response_class=HTMLResponse)
    async def findings_page(request: Request) -> HTMLResponse:
        state = request.query_params.get("state", "open")
        if state not in FINDING_STATES:
            state = "open"
        return render(
            request,
            "findings.html",
            findings=service.list_findings(limit=FINDINGS_LIMIT, state=state),
            state=state,
            counts=service.count_findings(),
            labels=watch_labels(),
            limit=FINDINGS_LIMIT,
        )

    # ------------------------------------------------------------- watches

    @app.get("/watches", response_class=HTMLResponse)
    async def watches_page(request: Request) -> HTMLResponse:
        return render(
            request,
            "watches.html",
            watches=service.list_watches(),
            dest_counts=service.enabled_destination_counts(),
        )

    @app.get("/watches/new", response_class=HTMLResponse)
    async def watch_new(request: Request) -> HTMLResponse:
        return await render_watch_form(request, WatchForm())

    @app.post("/watches")
    async def watch_create(request: Request) -> Response:
        form, data = await parse_watch_form(request)
        if isinstance(data, str):
            return await render_watch_form(request, form, error=data, status_code=400)
        try:
            service.create_watch(data)
        except (ValidationError, NotFoundError) as exc:
            error = service_error_text(exc, request_t(request))
            return await render_watch_form(request, form, error=error, status_code=400)
        return redirect("/", "watch_created")

    @app.get("/watches/{watch_id}/edit", response_class=HTMLResponse)
    async def watch_edit(request: Request, watch_id: int) -> HTMLResponse:
        watch = service.get_watch(watch_id)
        return await render_watch_form(request, watch_form_from(watch), watch=watch)

    @app.post("/watches/{watch_id}")
    async def watch_update(request: Request, watch_id: int) -> Response:
        watch = service.get_watch(watch_id)
        form, data = await parse_watch_form(request, existing=watch)
        if isinstance(data, str):
            return await render_watch_form(request, form, watch=watch, error=data, status_code=400)
        try:
            service.update_watch(watch_id, data)
        except (ValidationError, NotFoundError) as exc:
            error = service_error_text(exc, request_t(request))
            return await render_watch_form(request, form, watch=watch, error=error, status_code=400)
        return redirect("/", "watch_saved")

    @app.post("/watches/{watch_id}/delete")
    async def watch_delete(watch_id: int) -> Response:
        service.delete_watch(watch_id)
        return redirect("/watches", "watch_deleted")

    @app.post("/watches/{watch_id}/toggle")
    async def watch_toggle(request: Request, watch_id: int) -> Response:
        enable = (await request.form()).get("enabled") == "1"
        service.set_watch_enabled(watch_id, enable)
        return redirect("/", "watch_enabled" if enable else "watch_disabled")

    @app.post("/watches/{watch_id}/run")
    async def watch_run(watch_id: int) -> Response:
        result = await service.run_watch_now(watch_id)
        if not result.ok:
            return redirect("/", "run_failed")
        return redirect("/", "run_ok", new=result.new_findings)

    @app.post("/watches/{watch_id}/reset")
    async def watch_reset(watch_id: int) -> Response:
        service.reset_watch(watch_id)
        return redirect("/", "watch_reset")

    # ------------------------------------------------------------ profiles

    @app.get("/profiles", response_class=HTMLResponse)
    async def profiles_page(request: Request) -> HTMLResponse:
        return render(request, "profiles.html", **profiles_context(request))

    def profiles_error(
        request: Request,
        error: str,
        status: int = 400,
        open_form: int | None = None,
        open_dest: int | None = None,
    ) -> HTMLResponse:
        """Re-render the profiles page. No submitted credential is ever passed back."""
        return render(
            request,
            "profiles.html",
            status,
            **profiles_context(request, open_form, open_dest),
            error=error,
        )

    @app.post("/profiles")
    async def profile_create(request: Request) -> Response:
        name = str((await request.form()).get("name", ""))
        try:
            service.create_profile(name)
        except ValidationError:
            return render(
                request,
                "profiles.html",
                400,
                **profiles_context(request),
                error=request_t(request)("error.profile_name"),
                new_name=name,
            )
        return redirect("/profiles", "profile_created")

    @app.post("/profiles/{profile_id}")
    async def profile_rename(request: Request, profile_id: int) -> Response:
        name = str((await request.form()).get("name", ""))
        existing = service.get_profile(profile_id)
        # Renaming keeps the stored credentials file name (if its file is still there).
        keep = existing.credentials_secret
        keep = keep if service.credentials_file_exists(keep) else None
        try:
            service.update_profile(profile_id, name, keep)
        except ValidationError:
            return profiles_error(request, request_t(request)("error.profile_name"))
        return redirect("/profiles", "profile_saved")

    @app.post("/profiles/{profile_id}/credentials")
    async def profile_credentials(request: Request, profile_id: int) -> Response:
        service.get_profile(profile_id)  # 404 for an unknown profile
        t = request_t(request)
        reason = cred_block(request)
        if reason is not None:  # the server enforces the policy; hiding the form is not the control
            return profiles_error(request, t(CRED_BLOCK_KEYS[reason]), status=403)
        raw = await request.form()
        try:
            await service.set_member_credentials(
                profile_id, str(raw.get("id_number", "")), str(raw.get("password", ""))
            )
        except ValidationError as exc:
            text = str(exc)
            key = (
                "error.cred_id"
                if "ID number" in text
                else "error.cred_password"
                if "invalid password" in text
                else "error.cred_unwritable"
            )
            return profiles_error(request, t(key), open_form=profile_id)
        return redirect("/profiles", "cred_saved")

    @app.post("/profiles/{profile_id}/credentials/remove")
    async def profile_credentials_remove(request: Request, profile_id: int) -> Response:
        try:
            await service.remove_member_credentials(profile_id)
        except ValidationError:
            return profiles_error(request, request_t(request)("error.cred_unwritable"))
        return redirect("/profiles", "cred_removed")

    @app.post("/profiles/{profile_id}/member/test")
    async def profile_login_test(request: Request, profile_id: int) -> Response:
        service.get_profile(profile_id)
        try:
            outcome = await service.verify_member_login(profile_id)
        except ValidationError:
            return profiles_error(request, request_t(request)("error.cred_test_unavailable"))
        return redirect("/profiles", f"login_{outcome}")

    @app.post("/profiles/{profile_id}/member/reset")
    async def profile_member_reset(profile_id: int) -> Response:
        await service.reset_member_login(profile_id)
        return redirect("/profiles", "member_reset")

    @app.post("/profiles/{profile_id}/delete")
    async def profile_delete(profile_id: int) -> Response:
        service.delete_profile(profile_id)
        return redirect("/profiles", "profile_deleted")

    # ------------------------------------------------- notification destinations

    def destination_error(exc: ValidationError, t: Any) -> str:
        text = str(exc)
        for pattern, key in DESTINATION_ERRORS:
            if pattern.search(text):
                return t(key)
        return service_error_text(exc, t)

    @app.post("/profiles/{profile_id}/channels")
    async def destination_create(request: Request, profile_id: int) -> Response:
        service.get_profile(profile_id)
        raw = await request.form()
        language = str(raw.get("language", DEFAULT_LANGUAGE))
        t = request_t(request)
        if language not in LANGUAGES:
            return profiles_error(request, t("error.language_invalid"), open_dest=profile_id)
        try:
            service.create_channel(
                profile_id,
                str(raw.get("kind", "")),
                str(raw.get("target", "")),
                language=language,
            )
        except ValidationError as exc:
            return profiles_error(request, destination_error(exc, t), open_dest=profile_id)
        return redirect("/profiles", "dest_added")

    def own_channel(profile_id: int, channel_id: int) -> Any:
        channel = service.get_channel(channel_id)
        if channel.profile_id != profile_id:
            raise NotFoundError(f"Channel {channel_id} not found")
        return channel

    @app.post("/profiles/{profile_id}/channels/{channel_id}/delete")
    async def destination_delete(profile_id: int, channel_id: int) -> Response:
        own_channel(profile_id, channel_id)
        service.delete_channel(channel_id)
        return redirect("/profiles", "dest_removed")

    @app.post("/profiles/{profile_id}/channels/{channel_id}/toggle")
    async def destination_toggle(request: Request, profile_id: int, channel_id: int) -> Response:
        own_channel(profile_id, channel_id)
        enable = (await request.form()).get("enabled") == "1"
        service.set_channel_enabled(channel_id, enable)
        return redirect("/profiles", "dest_enabled" if enable else "dest_disabled")

    @app.post("/profiles/{profile_id}/channels/{channel_id}/test")
    async def destination_test(profile_id: int, channel_id: int) -> Response:
        channel = own_channel(profile_id, channel_id)
        notifier = notifiers.get(channel.kind)
        if notifier is None:
            return redirect("/profiles", "test_unconfigured")
        try:
            await notifier.send(channel.target, render_test_notification(channel.language))
        except Exception as exc:  # noqa: BLE001 - never echo details (they may hold the target)
            logger.warning("test message to channel %s failed (%s)", channel_id, type(exc).__name__)
            return redirect("/profiles", "test_failed")
        return redirect("/profiles", "test_ok")

    @app.post("/profiles/{profile_id}/telegram/connect")
    async def telegram_connect(request: Request, profile_id: int) -> Response:
        service.get_profile(profile_id)
        t = request_t(request)
        if telegram_linker is None:
            return profiles_error(request, t("error.tg_unconfigured"))
        try:
            await telegram_linker.create(profile_id, pick_language(request))
        except Exception as exc:  # noqa: BLE001 - shown as a localized message, never a 500
            logger.warning("telegram link could not be created (%s)", type(exc).__name__)
            return profiles_error(request, t("error.tg_unavailable"))
        return redirect("/profiles", "tg_pending")

    @app.get("/profiles/{profile_id}/telegram/status")
    async def telegram_status(profile_id: int) -> JSONResponse:
        service.get_profile(profile_id)
        if telegram_linker is None:
            return JSONResponse({"pending": False, "linked": False, "conflict": False})
        return JSONResponse(telegram_linker.status(profile_id))

    # The standalone channels pages are gone; old bookmarks land on the profiles page.
    @app.get("/channels")
    @app.get("/channels/{rest:path}")
    async def old_channels(rest: str = "") -> Response:
        return RedirectResponse("/profiles", status_code=303)

    return app
