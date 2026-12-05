"""Optional member provider wiring in main.py."""

import importlib.machinery
import logging
import sys
import types

from tor_finder import main


def _fake_playwright(monkeypatch):
    """Make ``playwright`` look installed, whether or not it is."""
    module = types.ModuleType("playwright")
    module.__spec__ = importlib.machinery.ModuleSpec("playwright", None)
    monkeypatch.setitem(sys.modules, "playwright", module)


def test_hybrid_mode_is_not_offered_without_playwright(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="tor_finder")
    monkeypatch.setitem(sys.modules, "playwright", None)  # not installed

    assert main.build_detail_providers() == {}
    assert "hybrid mode is not available (playwright is not installed)" in caplog.text
    assert "hybrid mode is available" not in caplog.text


def test_hybrid_mode_is_offered_only_when_the_member_module_imports(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="tor_finder")
    _fake_playwright(monkeypatch)

    monkeypatch.setitem(sys.modules, "tor_finder.providers.member", None)  # import fails
    assert main.build_detail_providers() == {}
    assert "hybrid mode is not available (ModuleNotFoundError)" in caplog.text

    caplog.clear()
    fake = types.ModuleType("tor_finder.providers.member")

    class MemberSlotProvider:
        name = "member"

    fake.MemberSlotProvider = MemberSlotProvider
    monkeypatch.setitem(sys.modules, "tor_finder.providers.member", fake)
    providers = main.build_detail_providers()
    assert list(providers) == ["member"] and isinstance(providers["member"], MemberSlotProvider)
    assert "hybrid mode is available" in caplog.text


def test_a_provider_that_cannot_be_constructed_disables_hybrid_mode(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="tor_finder")
    _fake_playwright(monkeypatch)
    fake = types.ModuleType("tor_finder.providers.member")

    class MemberSlotProvider:
        def __init__(self) -> None:
            raise RuntimeError("playwright is missing")

    fake.MemberSlotProvider = MemberSlotProvider
    monkeypatch.setitem(sys.modules, "tor_finder.providers.member", fake)
    assert main.build_detail_providers() == {}
    assert "hybrid mode is not available (RuntimeError)" in caplog.text
    assert "playwright is missing" not in caplog.text


def test_app_starts_and_stops_with_and_without_a_telegram_token(tmp_path):
    from fastapi.testclient import TestClient

    for index, env in enumerate(({}, {"TELEGRAM_BOT_TOKEN": "123456:test-token-value"})):
        env = {"TOR_FINDER_DB": str(tmp_path / f"{index}.db"), **env}
        with TestClient(main.build_app(env)) as client:  # runs the lifespan: tasks start and stop
            page = client.get("/profiles")
            assert page.status_code == 200
            assert ("/telegram/connect" in client.get("/profiles").text) is False  # no profile yet
            assert client.get("/healthz").json()["notifiers"] == (
                ["telegram"] if "TELEGRAM_BOT_TOKEN" in env else []
            )
