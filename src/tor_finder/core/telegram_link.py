"""Linking a profile to a Telegram chat without looking up the chat id.

The owner presses "Connect Telegram" for a profile. The server makes a one-time code
(``secrets.token_urlsafe``, 192 bits), stores only its SHA-256 hash with the creation time,
and shows ``https://t.me/<bot>?start=<code>``. While a code is pending a background task
long-polls ``getUpdates``; a ``/start <code>`` message that matches a live code creates (or
re-enables) a Telegram destination for that profile with the sender's chat id.

Neither codes, the bot token nor message texts are ever logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from tor_finder.contracts import Notification, NotifierError
from tor_finder.core.engine import Clock, israel_now
from tor_finder.core.messages import render_telegram_linked
from tor_finder.core.models import Channel, ChannelKind, Profile, TelegramLink
from tor_finder.i18n import normalize_language
from tor_finder.notifiers.telegram import TelegramConflictError

logger = logging.getLogger(__name__)

LINK_TTL = timedelta(minutes=15)
POLL_TIMEOUT_SECONDS = 25
RETRY_SECONDS = 10.0
IDLE_WAKE_SECONDS = 30.0
RECENT_LINK = timedelta(minutes=2)  # how long the page keeps saying "connected"
_START = re.compile(r"/start(?:@[A-Za-z0-9_]+)?[ \t]+(\S+)[ \t]*")


class TelegramClient(Protocol):
    async def send(self, target: str, notification: Notification) -> None: ...

    async def get_me(self) -> dict[str, Any]: ...

    async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class LinkOffer:
    code: str  # shown to the owner only; not stored in plain text anywhere on disk
    url: str
    bot_username: str
    expires_at: datetime


def hash_code(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


class TelegramLinker:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        notifier: TelegramClient,
        clock: Clock = israel_now,
        *,
        poll_timeout: int = POLL_TIMEOUT_SECONDS,
        retry_seconds: float = RETRY_SECONDS,
        idle_seconds: float = IDLE_WAKE_SECONDS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._sf = session_factory
        self._notifier = notifier
        self._clock = clock
        self._poll_timeout = poll_timeout
        self._retry_seconds = retry_seconds
        self._idle_seconds = idle_seconds
        self._sleep = sleep
        self._username: str | None = None
        self._offset: int | None = None
        self._offers: dict[int, LinkOffer] = {}  # for display; lost on restart (hash is not)
        self._linked: dict[int, datetime] = {}
        self._wake = asyncio.Event()
        self.conflict = False  # getUpdates was refused (webhook or another reader)

    # ------------------------------------------------------------ owner side

    async def create(self, profile_id: int, language: str) -> LinkOffer:
        """Make a new code for the profile (replacing its previous pending one).

        Raises ``LookupError`` for an unknown profile and ``NotifierError`` if the bot's
        username cannot be fetched.
        """
        with self._sf() as s:
            if s.get(Profile, profile_id) is None:
                raise LookupError(f"profile {profile_id} not found")
        username = await self._bot_username()
        code = secrets.token_urlsafe(24)
        now = self._clock()
        with self._sf() as s:
            self._purge(s, now)
            s.execute(delete(TelegramLink).where(TelegramLink.profile_id == profile_id))
            s.add(
                TelegramLink(
                    profile_id=profile_id,
                    code_hash=hash_code(code),
                    created_at=now,
                    language=normalize_language(language),
                )
            )
            s.commit()
        offer = LinkOffer(
            code=code,
            url=f"https://t.me/{username}?start={code}",
            bot_username=username,
            expires_at=now + LINK_TTL,
        )
        self._offers[profile_id] = offer
        self._linked.pop(profile_id, None)
        self.conflict = False  # try again: the owner may have removed the webhook
        self._wake.set()
        return offer

    def offer_for(self, profile_id: int) -> LinkOffer | None:
        """The live offer to display for a profile, if any."""
        offer = self._offers.get(profile_id)
        if offer is not None and offer.expires_at <= self._clock():
            del self._offers[profile_id]
            return None
        return offer

    def recently_linked(self, profile_id: int) -> bool:
        when = self._linked.get(profile_id)
        return when is not None and self._clock() - when <= RECENT_LINK

    def pending_count(self) -> int:
        """Codes that are still valid (unexpired and unused)."""
        cutoff = self._clock() - LINK_TTL
        with self._sf() as s:
            return len(
                list(s.scalars(select(TelegramLink.id).where(TelegramLink.created_at > cutoff)))
            )

    def status(self, profile_id: int) -> dict[str, bool]:
        return {
            "pending": self.offer_for(profile_id) is not None,
            "linked": self.recently_linked(profile_id),
            "conflict": self.conflict,
        }

    # ------------------------------------------------------------ polling side

    async def poll_once(self) -> int:
        """One ``getUpdates`` call; returns how many profiles were linked by it.

        Raises ``TelegramConflictError`` / ``NotifierError`` from the notifier.
        """
        updates = await self._notifier.get_updates(self._offset, self._poll_timeout)
        linked = 0
        for update in updates:
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                self._offset = max(self._offset or 0, update_id + 1)  # acknowledge it
            if await self._handle(update):
                linked += 1
        return linked

    async def run(self, stop: asyncio.Event) -> None:
        """Poll while a code is pending; otherwise sleep until one is created."""
        while not stop.is_set():
            if self.conflict or self.pending_count() == 0:
                self._wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), self._idle_seconds)
                continue
            try:
                await self.poll_once()
            except TelegramConflictError:
                self.conflict = True
                logger.warning("telegram polling refused: a webhook is set or another reader polls")
            except NotifierError as exc:
                logger.warning("telegram polling failed (%s)", type(exc).__name__)
                await self._sleep(self._retry_seconds)
            except Exception as exc:  # noqa: BLE001 - keep the task alive
                logger.error("telegram polling crashed (%s)", type(exc).__name__)
                await self._sleep(self._retry_seconds)

    # ------------------------------------------------------------- internals

    async def _bot_username(self) -> str:
        if self._username is None:
            username = (await self._notifier.get_me()).get("username")
            if not isinstance(username, str) or not username:
                raise NotifierError("Telegram error: the bot has no username")
            self._username = username
        return self._username

    def _purge(self, session: Session, now: datetime) -> None:
        session.execute(delete(TelegramLink).where(TelegramLink.created_at <= now - LINK_TTL))

    async def _handle(self, update: dict[str, Any]) -> bool:
        message = update.get("message")
        if not isinstance(message, dict):
            return False
        text = message.get("text")
        chat = message.get("chat")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if not isinstance(text, str) or not isinstance(chat_id, int) or isinstance(chat_id, bool):
            return False
        match = _START.fullmatch(text.strip())
        if match is None:
            return False
        now = self._clock()
        with self._sf() as s:
            self._purge(s, now)
            link = s.scalars(
                select(TelegramLink).where(TelegramLink.code_hash == hash_code(match.group(1)))
            ).first()
            if link is None:  # unknown, expired or already used: ignored, no reply
                s.commit()
                return False
            profile = s.get(Profile, link.profile_id)
            language = link.language
            profile_id = link.profile_id
            s.delete(link)  # single use
            if profile is None:
                s.commit()
                return False
            target = str(chat_id)
            existing = next(
                (
                    c
                    for c in profile.channels
                    if c.kind == ChannelKind.TELEGRAM.value and c.target == target
                ),
                None,
            )
            if existing is not None:
                existing.enabled = True
            else:
                s.add(
                    Channel(
                        profile_id=profile_id,
                        name=ChannelKind.TELEGRAM.value,
                        kind=ChannelKind.TELEGRAM.value,
                        target=target,
                        enabled=True,
                        language=language,
                    )
                )
            profile_name = profile.name
            s.commit()
        self._offers.pop(profile_id, None)
        self._linked[profile_id] = now
        logger.info("telegram linked for profile %s", profile_id)
        try:
            await self._notifier.send(target, render_telegram_linked(profile_name, language))
        except Exception as exc:  # noqa: BLE001 - the destination exists either way
            logger.warning("telegram confirmation failed (%s)", type(exc).__name__)
        return True
