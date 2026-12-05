"""Wiring and entry point: database, provider, notifiers, engine, service, web."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import inspect
import logging
import os
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from tor_finder.contracts import SlotDetailProvider
from tor_finder.core.db import open_database
from tor_finder.core.engine import Engine
from tor_finder.core.models import DETAIL_PROVIDER
from tor_finder.core.service import Service
from tor_finder.core.telegram_link import TelegramLinker
from tor_finder.notifiers.factory import build_notifiers_from_env
from tor_finder.providers.public import PublicProvider
from tor_finder.web import security
from tor_finder.web.app import create_app

logger = logging.getLogger("tor_finder")

DEFAULT_DB = "/data/tor_finder.db"
DEFAULT_HOST = "0.0.0.0"  # container default; LAN-only by design (see README)
DEFAULT_PORT = 8080


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )
    # httpx logs full request URLs at INFO; keep them out of the logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def build_detail_providers() -> dict[str, SlotDetailProvider]:
    """The member slot provider, only if it can work here.

    The module may be missing and Playwright may be absent in a slim image; in both
    cases hybrid mode is simply not offered and public monitoring is unaffected.
    The member module imports Playwright lazily, so its absence is checked here.
    """
    if importlib.util.find_spec("playwright") is None:
        logger.info("hybrid mode is not available (playwright is not installed)")
        return {}
    try:
        from tor_finder.providers.member import MemberSlotProvider

        providers: dict[str, SlotDetailProvider] = {DETAIL_PROVIDER: MemberSlotProvider()}
    except Exception as exc:  # noqa: BLE001 - ImportError normally; never stop the service
        logger.info("hybrid mode is not available (%s)", type(exc).__name__)
        return {}
    logger.info("hybrid mode is available")
    return providers


def build_app(env: Mapping[str, str] | None = None) -> FastAPI:
    env = os.environ if env is None else env
    # Identity settings are checked first: a bad value must stop the start before anything opens.
    auth_mode = security.parse_auth_mode(env.get("TOR_FINDER_AUTH"))
    trusted = security.parse_trusted_proxies(env.get("TOR_FINDER_TRUSTED_PROXIES"))
    security.validate_auth_config(auth_mode, trusted)
    admin_groups = security.parse_admin_groups(env.get("TOR_FINDER_ADMIN_GROUPS"))
    dev_identity = security.parse_dev_identity(env.get("TOR_FINDER_DEV_IDENTITY"), admin_groups)
    if dev_identity is not None and auth_mode != security.AUTH_NONE:
        logger.warning("TOR_FINDER_DEV_IDENTITY is ignored: it is only honoured with TOR_FINDER_AUTH=none")
        dev_identity = None
    if auth_mode == security.AUTH_FORWARD:
        logger.info("authentication: identity is taken from the trusted proxy (forward)")
    elif dev_identity is not None:
        logger.warning(
            "TOR_FINDER_DEV_IDENTITY is active: the app behaves as if a user were logged in "
            "(full access control), but there is NO authentication; for local testing only"
        )
    else:
        logger.info(
            "authentication is off (TOR_FINDER_AUTH=none): everyone is an administrator; "
            "do not expose this instance"
        )
    session_factory = open_database(env.get("TOR_FINDER_DB", DEFAULT_DB))
    provider = PublicProvider()
    providers = {"public": provider}
    notifiers = build_notifiers_from_env(env)
    detail_providers = build_detail_providers()
    engine = Engine(session_factory, providers, notifiers, detail_providers=detail_providers)
    service = Service(session_factory, engine, providers, detail_providers=detail_providers)
    service.clear_invalid_credentials()
    telegram = notifiers.get("telegram")
    linker = TelegramLinker(session_factory, telegram) if telegram is not None else None  # type: ignore[arg-type]
    logger.info("notifiers configured: %s", ", ".join(sorted(notifiers)) or "none")

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        stop = asyncio.Event()
        task = asyncio.create_task(engine.run_forever(stop), name="engine")
        link_task = (
            asyncio.create_task(linker.run(stop), name="telegram-link") if linker else None
        )
        logger.info("engine started")
        try:
            yield
        finally:
            stop.set()
            task.cancel()  # do not wait out the 30 s sleep between ticks
            if link_task is not None:
                link_task.cancel()  # nor the 25 s long poll
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if link_task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await link_task
            await provider.aclose()
            for detail_provider in detail_providers.values():
                close = getattr(detail_provider, "aclose", None)
                if callable(close):
                    result = close()
                    if inspect.isawaitable(result):
                        await result
            logger.info("engine stopped")

    form_mode = security.parse_form_mode(env.get("TOR_FINDER_CREDENTIALS_FORM"))
    if form_mode == security.FORM_INSECURE:
        logger.warning(
            "credentials form is enabled over plain HTTP (TOR_FINDER_CREDENTIALS_FORM=insecure): "
            "passwords travel unencrypted; use only for local testing"
        )
    return create_app(
        service,
        notifiers,
        lifespan=lifespan,
        credentials_form=form_mode,
        trusted_proxies=trusted,
        telegram_linker=linker,
        auth_mode=auth_mode,
        admin_groups=admin_groups,
        dev_identity=dev_identity,
    )


def main() -> None:
    configure_logging()
    try:
        app = build_app()
    except security.ConfigError as exc:
        sys.exit(f"tor-finder: configuration error: {exc}")
    host = os.environ.get("TOR_FINDER_HOST", DEFAULT_HOST)
    port = int(os.environ.get("TOR_FINDER_PORT", DEFAULT_PORT))
    # proxy_headers=False: forwarded headers are interpreted by the app itself, and only from the
    # peers in TOR_FINDER_TRUSTED_PROXIES (uvicorn would trust 127.0.0.1 and rewrite the peer).
    uvicorn.run(app, host=host, port=port, log_config=None, proxy_headers=False)


if __name__ == "__main__":
    main()
