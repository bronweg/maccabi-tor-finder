"""Build notifiers from environment variables (with Docker-secret `_FILE` support)."""

from __future__ import annotations

import os
from collections.abc import Mapping

from tor_finder.contracts import Notifier
from tor_finder.notifiers.email import EmailNotifier
from tor_finder.notifiers.telegram import TelegramNotifier

DEFAULT_SMTP_PORT = 587


def _read(env: Mapping[str, str], name: str) -> str | None:
    """Value of `name`, or of the file named by `name_FILE` (which wins). Empty means unset."""
    file_var = f"{name}_FILE"
    path = env.get(file_var)
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                value = fh.read().strip()
        except OSError as exc:
            raise ValueError(
                f"{file_var} points to a file that cannot be read ({type(exc).__name__})"
            ) from None
        return value or None
    value = env.get(name, "").strip()
    return value or None


def build_notifiers_from_env(env: Mapping[str, str] = os.environ) -> dict[str, Notifier]:
    notifiers: dict[str, Notifier] = {}

    token = _read(env, "TELEGRAM_BOT_TOKEN")
    if token:
        notifiers["telegram"] = TelegramNotifier(token)

    smtp = {
        name: _read(env, name)
        for name in ("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM")
    }
    # SMTP_PORT alone does not enable email: compose.yaml always sets it (default 587).
    if any(smtp.values()):
        port_raw = _read(env, "SMTP_PORT")
        for name, value in smtp.items():
            if not value:
                raise ValueError(f"SMTP is partly configured: {name} is missing")
        try:
            port = int(port_raw) if port_raw else DEFAULT_SMTP_PORT
        except ValueError:
            raise ValueError("SMTP_PORT must be an integer") from None
        notifiers["email"] = EmailNotifier(
            host=smtp["SMTP_HOST"],  # type: ignore[arg-type]
            port=port,
            username=smtp["SMTP_USERNAME"],  # type: ignore[arg-type]
            password=smtp["SMTP_PASSWORD"],  # type: ignore[arg-type]
            sender=smtp["SMTP_FROM"],  # type: ignore[arg-type]
        )
    return notifiers
