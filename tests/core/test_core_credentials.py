"""Credentials files written by the application and the service around them."""

import os
import stat

import pytest
from core_helpers import Env, FakeDetailProvider

from tor_finder.contracts import ProviderAuthError, ProviderError
from tor_finder.core import credentials
from tor_finder.core.service import NotFoundError, Service, ValidationError

ID = "123456789"
PASSWORD = "Zq9!pw-XYZ"  # a made-up value; it must never appear in logs or messages


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_file_has_two_lines_and_mode_0600_whatever_the_umask(tmp_path):
    old = os.umask(0)
    try:
        credentials.write_credentials(tmp_path, "profile-1", ID, PASSWORD)
    finally:
        os.umask(old)
    path = tmp_path / "profile-1"
    assert path.read_text() == f"{ID}\n{PASSWORD}\n" and mode(path) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["profile-1"]  # no temporary file left


def test_missing_directory_is_created_with_mode_0700(tmp_path):
    target = tmp_path / "creds"
    credentials.write_credentials(target, "profile-2", ID, PASSWORD)
    assert mode(target) == 0o700 and mode(target / "profile-2") == 0o600


def test_replace_is_atomic_and_a_failure_keeps_the_old_file(tmp_path, monkeypatch):
    credentials.write_credentials(tmp_path, "profile-1", ID, "old-password")
    inode = (tmp_path / "profile-1").stat().st_ino
    credentials.write_credentials(tmp_path, "profile-1", ID, "new-password")
    assert (tmp_path / "profile-1").read_text() == f"{ID}\nnew-password\n"
    assert (tmp_path / "profile-1").stat().st_ino != inode  # a rename, not an in-place write

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        credentials.write_credentials(tmp_path, "profile-1", ID, "third")
    assert (tmp_path / "profile-1").read_text() == f"{ID}\nnew-password\n"
    assert [p.name for p in tmp_path.iterdir()] == ["profile-1"]


@pytest.mark.parametrize("value", ["12345", "123456789", "000000001"])
def test_valid_id_numbers(value):
    assert credentials.valid_id_number(value)


@pytest.mark.parametrize(
    "value", ["", "1234", "1234567890", "12 456", "12a45", "١٢٣٤٥٦٧", "-12345", "12345\n", "1.2345"]
)
def test_invalid_id_numbers(value):
    assert not credentials.valid_id_number(value)


@pytest.mark.parametrize("value", ["x", "pass word", " lead", "ססמה-123", "p" * 128])
def test_valid_passwords(value):
    assert credentials.valid_password(value)


@pytest.mark.parametrize(
    "value",
    ["", "   ", "p" * 129, "a\nb", "a\rb", "a\x00b", "a\tb", "a\x7fb", "a\x0bb", "a\x85b",
     "a\u2028b", "a\u2029b", "pw\n"],
)  # fmt: skip
def test_invalid_passwords(value):
    assert not credentials.valid_password(value)


def test_directory_writable(tmp_path):
    assert credentials.directory_writable(tmp_path)
    assert credentials.directory_writable(tmp_path / "missing" / "deeper")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        assert not credentials.directory_writable(locked)
        assert not credentials.directory_writable(locked / "sub")
    finally:
        locked.chmod(0o700)


class VerifyingProvider(FakeDetailProvider):
    def __init__(self):
        super().__init__()
        self.error = None
        self.verified = []

    async def verify_login(self, ref):
        self.verified.append(ref)
        if self.verify_error is not None:
            raise self.verify_error

    verify_error = None


def make(verifying=False):
    env = Env()
    if verifying:
        env.detail = VerifyingProvider()
    svc = Service(
        env.sf,
        env.engine,
        {"public": env.provider},
        clock=env.clock,
        detail_providers={"member": env.detail},
        secrets_dir=env.secrets_dir,
    )
    return env, svc


async def test_set_writes_the_derived_file_and_points_the_profile_at_it(caplog):
    caplog.set_level("DEBUG")
    env, svc = make()
    profile = svc.create_profile("Dana")
    with env.sf() as s:  # a stale block from before
        s.get(type(profile), profile.id).member_login_blocked = True
        s.commit()
    updated = await svc.set_member_credentials(profile.id, f" {ID} ", PASSWORD)
    assert updated.credentials_secret == f"profile-{profile.id}"
    stored = svc.get_profile(profile.id)
    assert stored.credentials_secret == "profile-1" and stored.credentials_saved_at == env.clock.now
    assert stored.member_login_blocked is False
    assert (env.secrets_dir / "profile-1").read_text() == f"{ID}\n{PASSWORD}\n"
    assert mode(env.secrets_dir / "profile-1") == 0o600
    assert svc.credentials_state(stored) == "app" and env.detail.resets == ["profile-1"]
    assert ID not in caplog.text and PASSWORD not in caplog.text
    assert "profile 1: member credentials set" in caplog.text
    await svc.set_member_credentials(profile.id, ID, "other-pw")
    assert "profile 1: member credentials replaced" in caplog.text
    assert "other-pw" not in caplog.text


@pytest.mark.parametrize(
    ("id_number", "password"),
    [("12", PASSWORD), (ID, ""), (ID, "a\nb"), ("abcdef", "x"), (ID, "p" * 129)],
)
async def test_invalid_input_is_refused_without_a_trace(id_number, password, caplog):
    caplog.set_level("DEBUG")
    env, svc = make()
    profile = svc.create_profile("Dana")
    with pytest.raises(ValidationError) as info:
        await svc.set_member_credentials(profile.id, id_number, password)
    assert (id_number or "<empty>") not in str(info.value) or id_number == ""
    assert password.strip() == "" or password not in str(info.value)
    assert (
        list(env.secrets_dir.iterdir()) == []
        and svc.get_profile(profile.id).credentials_secret is None
    )
    assert id_number not in caplog.text or id_number == ""


async def test_an_external_file_keeps_working_and_survives_replacement_and_removal():
    env, svc = make()
    env.secret("maccabi-owner")
    original = (env.secrets_dir / "maccabi-owner").read_text()
    profile = svc.create_profile("Owner", credentials_secret="maccabi-owner")
    assert svc.credentials_state(profile) == "external"
    await svc.set_member_credentials(profile.id, ID, PASSWORD)  # switches to the derived file
    assert svc.get_profile(profile.id).credentials_secret == "profile-1"
    assert (env.secrets_dir / "maccabi-owner").read_text() == original
    # an external reference removed through the app: the reference goes, the file stays
    other = svc.create_profile("Other", credentials_secret="maccabi-owner")
    await svc.remove_member_credentials(other.id)
    assert svc.get_profile(other.id).credentials_secret is None
    assert (env.secrets_dir / "maccabi-owner").read_text() == original


async def test_remove_deletes_only_the_app_file_and_resets_the_profile():
    env, svc = make()
    env.secret("keep-me")  # an unrelated external file with a look-alike name
    profile = svc.create_profile("Dana")
    await svc.set_member_credentials(profile.id, ID, PASSWORD)
    wid = env.add_watch(provider="hybrid", profile_id=profile.id)
    with env.sf() as s:
        p = s.get(type(profile), profile.id)
        p.member_login_blocked, p.member_last_error = True, "x"
        s.commit()
    removed = await svc.remove_member_credentials(profile.id)
    assert not (env.secrets_dir / "profile-1").exists() and (env.secrets_dir / "keep-me").exists()
    assert removed.credentials_secret is None and removed.credentials_saved_at is None
    assert svc.get_profile(profile.id).member_login_blocked is False
    assert env.watch(wid).provider == "public"
    assert svc.credentials_state(svc.get_profile(profile.id)) == "none"
    await svc.remove_member_credentials(profile.id)  # idempotent


async def test_deleting_a_profile_deletes_its_app_file_but_never_an_external_one():
    env, svc = make()
    env.secret("maccabi-owner")
    app_profile = svc.create_profile("A")
    await svc.set_member_credentials(app_profile.id, ID, PASSWORD)
    ext_profile = svc.create_profile("B", credentials_secret="maccabi-owner")
    svc.delete_profile(app_profile.id)
    assert not (env.secrets_dir / "profile-1").exists()
    svc.delete_profile(ext_profile.id)
    assert (env.secrets_dir / "maccabi-owner").exists()
    with pytest.raises(NotFoundError):
        await svc.set_member_credentials(99, ID, PASSWORD)


async def test_unwritable_directory_is_reported_and_nothing_changes():
    env, svc = make()
    profile = svc.create_profile("Dana")
    env.secrets_dir.chmod(0o500)
    try:
        assert svc.credentials_writable() is False
        with pytest.raises(ValidationError, match="not writable"):
            await svc.set_member_credentials(profile.id, ID, PASSWORD)
    finally:
        env.secrets_dir.chmod(0o700)
    assert svc.get_profile(profile.id).credentials_secret is None


async def test_login_test_outcomes_block_or_clear_the_profile(caplog):
    caplog.set_level("DEBUG")
    env, svc = make(verifying=True)
    assert svc.can_verify_login()
    profile = svc.create_profile("Dana")
    with pytest.raises(ValidationError):  # nothing to test yet
        await svc.verify_member_login(profile.id)
    await svc.set_member_credentials(profile.id, ID, PASSWORD)
    assert await svc.verify_member_login(profile.id) == "ok"
    assert env.detail.verified == ["profile-1"]

    env.detail.verify_error = ProviderAuthError("credentials 'profile-1' rejected")
    assert await svc.verify_member_login(profile.id) == "failed"
    stored = svc.get_profile(profile.id)
    assert stored.member_login_blocked and "profile-1" not in stored.member_last_error

    env.detail.verify_error = ProviderError("login for 'profile-1' rate-limited; retry in 30s")
    assert await svc.verify_member_login(profile.id) == "busy"
    assert svc.get_profile(profile.id).member_login_blocked  # a busy answer changes nothing
    env.detail.verify_error = ProviderError("portal down")
    assert await svc.verify_member_login(profile.id) == "error"
    env.detail.verify_error = RuntimeError("bug")
    assert await svc.verify_member_login(profile.id) == "error"

    env.detail.verify_error = None
    assert await svc.verify_member_login(profile.id) == "ok"
    assert svc.get_profile(profile.id).member_login_blocked is False
    assert ID not in caplog.text and PASSWORD not in caplog.text


def test_login_test_is_unavailable_without_the_provider_method():
    _, svc = make()
    assert svc.can_verify_login() is False
