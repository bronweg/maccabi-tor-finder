import pytest

from tor_finder.notifiers import EmailNotifier, TelegramNotifier, build_notifiers_from_env

SMTP = {
    "SMTP_HOST": "smtp.example.com",
    "SMTP_USERNAME": "user",
    "SMTP_PASSWORD": "pw",
    "SMTP_FROM": "from@example.com",
}


def test_nothing_configured():
    assert build_notifiers_from_env({}) == {}


def test_empty_values_count_as_unset():
    assert build_notifiers_from_env({"TELEGRAM_BOT_TOKEN": "", "SMTP_HOST": ""}) == {}


def test_a_port_alone_does_not_configure_email():
    # compose.yaml always sets SMTP_PORT (default 587), also when email is not used.
    assert build_notifiers_from_env({"SMTP_PORT": "587", "SMTP_HOST": ""}) == {}


def test_telegram_only():
    result = build_notifiers_from_env({"TELEGRAM_BOT_TOKEN": "tok"})
    assert set(result) == {"telegram"}
    assert isinstance(result["telegram"], TelegramNotifier)


def test_email_only_default_port():
    result = build_notifiers_from_env(dict(SMTP))
    assert set(result) == {"email"}
    n = result["email"]
    assert isinstance(n, EmailNotifier)
    assert n._port == 587
    assert n._sender == "from@example.com"


def test_email_custom_port_and_both_channels():
    result = build_notifiers_from_env({**SMTP, "SMTP_PORT": "465", "TELEGRAM_BOT_TOKEN": "t"})
    assert set(result) == {"telegram", "email"}
    assert result["email"]._port == 465


def test_file_variants_win_and_are_stripped(tmp_path):
    token = tmp_path / "token"
    token.write_text("  file-token\n")
    pw = tmp_path / "pw"
    pw.write_text("file-pw\n")
    result = build_notifiers_from_env(
        {
            "TELEGRAM_BOT_TOKEN": "env-token",
            "TELEGRAM_BOT_TOKEN_FILE": str(token),
            **SMTP,
            "SMTP_PASSWORD_FILE": str(pw),
        }
    )
    assert result["telegram"]._token == "file-token"
    assert result["email"]._password == "file-pw"


def test_unreadable_file_names_variable_not_path(tmp_path):
    missing = tmp_path / "nope"
    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN_FILE"):
        build_notifiers_from_env({"TELEGRAM_BOT_TOKEN_FILE": str(missing)})


def test_partial_smtp_names_missing_variable():
    env = {k: v for k, v in SMTP.items() if k != "SMTP_FROM"}
    with pytest.raises(ValueError, match="SMTP_FROM"):
        build_notifiers_from_env(env)


def test_partial_smtp_does_not_leak_values():
    with pytest.raises(ValueError) as info:
        build_notifiers_from_env({"SMTP_HOST": "h", "SMTP_PASSWORD": "topsecret"})
    assert "topsecret" not in str(info.value)


def test_invalid_port():
    with pytest.raises(ValueError, match="SMTP_PORT"):
        build_notifiers_from_env({**SMTP, "SMTP_PORT": "abc"})
