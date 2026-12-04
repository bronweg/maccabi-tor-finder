"""Credentials files written by the application: ``<secrets dir>/profile-<id>``.

Format (the one ``providers/member.py`` reads): line 1 ID number, line 2 password.
Nothing here logs, returns or raises with the values.
"""

from __future__ import annotations

import contextlib
import os
import secrets
from pathlib import Path

ID_MIN_DIGITS = 5
ID_MAX_DIGITS = 9
PASSWORD_MAX_LENGTH = 128


def derived_name(profile_id: int) -> str:
    """File name the application uses for a profile; nobody types it."""
    return f"profile-{profile_id}"


def valid_id_number(value: str) -> bool:
    """ASCII digits only, 5 to 9 of them (no checksum on purpose)."""
    return (
        value.isascii()
        and value.isdigit()
        and ID_MIN_DIGITS <= len(value) <= ID_MAX_DIGITS
    )


def valid_password(value: str) -> bool:
    """Non-empty, at most 128 characters, a single line without control characters."""
    return (
        bool(value.strip())
        and len(value) <= PASSWORD_MAX_LENGTH
        and all(ord(c) >= 32 and ord(c) != 127 for c in value)
        and value.splitlines() == [value]  # no \\n, \\r, \\x85, U+2028 ...
    )


def directory_writable(directory: Path) -> bool:
    """True if files can be created in ``directory`` (or it can be created under its parent)."""
    probe = directory
    while not probe.exists():
        if probe.parent == probe:
            return False
        probe = probe.parent
    return probe.is_dir() and os.access(probe, os.W_OK | os.X_OK)


def write_credentials(directory: Path, name: str, id_number: str, password: str) -> None:
    """Atomically create or replace ``directory/name`` with mode 0600.

    The directory is created with mode 0700 when missing. The data goes to a temporary file
    in the same directory (opened ``O_EXCL`` with mode 0600), is fsynced, then renamed over
    the target, so a reader never sees a half-written file.
    """
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = directory / f".{name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            os.fchmod(handle.fileno(), 0o600)  # not weakened or widened by the umask
            handle.write(f"{id_number}\n{password}\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, directory / name)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    with contextlib.suppress(OSError):  # make the rename itself durable
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def remove_credentials(directory: Path, name: str) -> None:
    """Delete ``directory/name``; a missing file is fine."""
    (directory / name).unlink(missing_ok=True)
