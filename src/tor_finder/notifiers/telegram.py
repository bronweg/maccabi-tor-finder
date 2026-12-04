"""Telegram Bot API notifier."""

from __future__ import annotations

from typing import Any

import httpx

from tor_finder.contracts import Notification, NotifierError

MAX_MESSAGE_LENGTH = 4096
_TIMEOUT = 15.0


def split_text(text: str, limit: int = MAX_MESSAGE_LENGTH) -> list[str]:
    """Split text into chunks of at most `limit` characters, preferring line boundaries."""
    chunks: list[str] = []
    current: str | None = None  # None means no line collected yet
    for line in text.split("\n"):
        # A single over-long line has to be cut hard.
        while len(line) > limit:
            if current is not None:
                chunks.append(current)
                current = None
            chunks.append(line[:limit])
            line = line[limit:]
        if current is None:
            current = line
        elif len(current) + 1 + len(line) <= limit:
            current = f"{current}\n{line}"
        else:
            chunks.append(current)
            current = line
    if current is not None:
        chunks.append(current)
    return [c for c in chunks if c.strip()]


class TelegramConflictError(NotifierError):
    """``getUpdates`` was refused with HTTP 409: a webhook is set, or another reader polls."""


class TelegramNotifier:
    kind = "telegram"

    def __init__(self, bot_token: str, client: httpx.AsyncClient | None = None) -> None:
        self._token = bot_token
        self._client = client

    def __repr__(self) -> str:
        return "TelegramNotifier(bot_token='***')"

    async def send(self, target: str, notification: Notification) -> None:
        text = f"{notification.subject}\n\n{notification.body}"
        for part in split_text(text):
            await self._send_part(target, part)

    async def get_me(self) -> dict[str, Any]:
        """The bot's own record (``username`` is what a ``t.me`` link needs)."""
        result = await self._call("getMe", {}, _TIMEOUT)
        if not isinstance(result, dict):
            raise NotifierError("Telegram error: unexpected getMe answer")
        return result

    async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        """Long-poll for new messages. ``offset`` acknowledges every update below it.

        Raises ``TelegramConflictError`` on HTTP 409 (webhook or a second reader).
        """
        payload: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        result = await self._call("getUpdates", payload, timeout + _TIMEOUT)
        if not isinstance(result, list):
            raise NotifierError("Telegram error: unexpected getUpdates answer")
        return [item for item in result if isinstance(item, dict)]

    async def _call(self, method: str, payload: dict[str, Any], timeout: float) -> Any:
        """POST a Bot API method; the token never appears in an error or a log line."""
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        try:
            if self._client is not None:
                response = await self._client.post(url, json=payload, timeout=timeout)
            else:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise NotifierError(f"Telegram request failed: {type(exc).__name__}") from None
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code == 409:
            raise TelegramConflictError("Telegram refused getUpdates (HTTP 409)")
        if response.status_code != 200 or not (isinstance(data, dict) and data.get("ok") is True):
            description = data.get("description") if isinstance(data, dict) else None
            raise NotifierError(
                f"Telegram error (HTTP {response.status_code}): {description or 'no description'}"
            )
        return data.get("result")

    async def _send_part(self, chat_id: str, text: str) -> None:
        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        try:
            if self._client is not None:
                response = await self._client.post(url, json=payload, timeout=_TIMEOUT)
            else:
                async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                    response = await client.post(url, json=payload)
        except httpx.HTTPError as exc:
            # httpx messages can contain the URL, and with it the token.
            raise NotifierError(f"Telegram request failed: {type(exc).__name__}") from None

        try:
            data = response.json()
        except ValueError:
            data = None
        ok = isinstance(data, dict) and data.get("ok") is True
        if response.status_code != 200 or not ok:
            description = data.get("description") if isinstance(data, dict) else None
            detail = description or "no description"
            raise NotifierError(f"Telegram error (HTTP {response.status_code}): {detail}")
