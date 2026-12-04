"""SMTP e-mail notifier. TLS is mandatory and certificates are always validated."""

from __future__ import annotations

from email.message import EmailMessage

import aiosmtplib

from tor_finder.contracts import Notification, NotifierError

IMPLICIT_TLS_PORT = 465
_TIMEOUT = 30.0


class EmailNotifier:
    kind = "email"

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        sender: str,
        start_tls: bool = True,
    ) -> None:
        if not start_tls and port != IMPLICIT_TLS_PORT:
            raise ValueError("Unencrypted SMTP is not supported: STARTTLS cannot be disabled")
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._sender = sender

    def __repr__(self) -> str:
        return (
            f"EmailNotifier(host={self._host!r}, port={self._port!r}, "
            f"username={self._username!r}, password='***', sender={self._sender!r})"
        )

    def _build_message(self, target: str, notification: Notification) -> EmailMessage:
        message = EmailMessage()
        message["From"] = self._sender
        message["To"] = target
        # Headers must be single-line.
        message["Subject"] = " ".join(notification.subject.split())
        message.set_content(notification.body, subtype="plain", charset="utf-8")
        return message

    async def send(self, target: str, notification: Notification) -> None:
        try:
            message = self._build_message(target, notification)
        except ValueError as exc:
            raise NotifierError(f"Invalid e-mail message: {self._scrub(str(exc))}") from None
        implicit_tls = self._port == IMPLICIT_TLS_PORT
        try:
            await aiosmtplib.send(
                message,
                hostname=self._host,
                port=self._port,
                username=self._username,
                password=self._password,
                use_tls=implicit_tls,
                start_tls=not implicit_tls,
                timeout=_TIMEOUT,
            )
        except (aiosmtplib.SMTPException, OSError) as exc:
            detail = self._scrub(str(exc))
            raise NotifierError(f"SMTP delivery failed ({type(exc).__name__}): {detail}") from None

    def _scrub(self, text: str) -> str:
        if self._password:
            text = text.replace(self._password, "***")
        return text
