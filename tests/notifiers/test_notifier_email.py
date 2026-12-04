import aiosmtplib
import pytest

from tor_finder.contracts import Notification, Notifier, NotifierError
from tor_finder.notifiers import EmailNotifier

PASSWORD = "p@ss-SECRET"


@pytest.fixture
def sent(monkeypatch):
    calls = []

    async def fake_send(message, **kwargs):
        calls.append((message, kwargs))

    monkeypatch.setattr(aiosmtplib, "send", fake_send)
    return calls


def make(port=587, **kw):
    return EmailNotifier("smtp.example.com", port, "user", PASSWORD, "from@example.com", **kw)


def test_is_notifier_and_repr_hides_password():
    n = make()
    assert isinstance(n, Notifier)
    assert n.kind == "email"
    assert PASSWORD not in repr(n)


async def test_message_headers_and_utf8_body(sent):
    await make().send("to@example.com", Notification("תור פנוי / זמן פנוי", "שלום\nלהתראות"))
    message, kwargs = sent[0]
    assert message["From"] == "from@example.com"
    assert message["To"] == "to@example.com"
    assert message["Subject"] == "תור פנוי / זמן פנוי"
    assert message.get_content_type() == "text/plain"
    assert message.get_content_charset() == "utf-8"
    assert message.get_content().strip() == "שלום\nלהתראות"
    assert kwargs["hostname"] == "smtp.example.com"
    assert kwargs["username"] == "user"
    assert kwargs["password"] == PASSWORD
    assert "validate_certs" not in kwargs and "cert_bundle" not in kwargs


async def test_subject_newlines_collapsed(sent):
    await make().send("to@example.com", Notification("a\r\nBcc: evil@example.com", "b"))
    message, _ = sent[0]
    assert "\n" not in message["Subject"]
    assert message["Bcc"] is None


async def test_port_587_uses_starttls(sent):
    await make(587).send("t@example.com", Notification("s", "b"))
    _, kwargs = sent[0]
    assert kwargs["port"] == 587
    assert kwargs["start_tls"] is True
    assert kwargs["use_tls"] is False


async def test_port_465_uses_implicit_tls(sent):
    await make(465).send("t@example.com", Notification("s", "b"))
    _, kwargs = sent[0]
    assert kwargs["port"] == 465
    assert kwargs["use_tls"] is True
    assert kwargs["start_tls"] is False


def test_cannot_disable_starttls():
    with pytest.raises(ValueError):
        make(587, start_tls=False)


async def test_failure_raises_without_password(monkeypatch):
    async def boom(message, **kwargs):
        raise aiosmtplib.SMTPAuthenticationError(535, f"bad login {PASSWORD}")

    monkeypatch.setattr(aiosmtplib, "send", boom)
    with pytest.raises(NotifierError) as info:
        await make().send("t@example.com", Notification("s", "b"))
    assert PASSWORD not in str(info.value)
    assert "535" in str(info.value)


async def test_os_error_wrapped(monkeypatch):
    async def boom(message, **kwargs):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(aiosmtplib, "send", boom)
    with pytest.raises(NotifierError, match="refused"):
        await make().send("t@example.com", Notification("s", "b"))
