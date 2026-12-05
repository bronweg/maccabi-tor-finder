import httpx
import pytest
import respx

from tor_finder.contracts import Notification, Notifier, NotifierError
from tor_finder.notifiers import TelegramNotifier
from tor_finder.notifiers.telegram import MAX_MESSAGE_LENGTH, split_text

TOKEN = "123456:SECRET-token-value"
URL = f"https://api.telegram.org/bot{TOKEN}/sendMessage"


def test_is_notifier():
    n = TelegramNotifier(TOKEN)
    assert isinstance(n, Notifier)
    assert n.kind == "telegram"
    assert TOKEN not in repr(n)


@respx.mock
async def test_send_success():
    route = respx.post(URL).respond(200, json={"ok": True, "result": {}})
    await TelegramNotifier(TOKEN).send("42", Notification("שלום", "להתראות\nhttps://x.example"))
    assert route.call_count == 1
    import json

    payload = json.loads(route.calls[0].request.content)
    assert payload["chat_id"] == "42"
    assert payload["text"] == "שלום\n\nלהתראות\nhttps://x.example"
    assert payload["disable_web_page_preview"] is True
    assert "parse_mode" not in payload


@respx.mock
async def test_uses_injected_client():
    route = respx.post(URL).respond(200, json={"ok": True})
    async with httpx.AsyncClient() as client:
        await TelegramNotifier(TOKEN, client=client).send("1", Notification("s", "b"))
    assert route.call_count == 1


@respx.mock
async def test_api_error_uses_description():
    respx.post(URL).respond(400, json={"ok": False, "description": "Bad Request: chat not found"})
    with pytest.raises(NotifierError, match="chat not found") as info:
        await TelegramNotifier(TOKEN).send("1", Notification("s", "b"))
    assert TOKEN not in str(info.value)


@respx.mock
async def test_ok_false_with_200_raises():
    respx.post(URL).respond(200, json={"ok": False, "description": "nope"})
    with pytest.raises(NotifierError, match="nope"):
        await TelegramNotifier(TOKEN).send("1", Notification("s", "b"))


@respx.mock
async def test_non_json_error_raises():
    respx.post(URL).respond(502, text="<html>bad gateway</html>")
    with pytest.raises(NotifierError, match="502"):
        await TelegramNotifier(TOKEN).send("1", Notification("s", "b"))


@respx.mock
async def test_network_error_hides_token():
    respx.post(URL).mock(side_effect=httpx.ConnectError(f"cannot connect to {URL}"))
    with pytest.raises(NotifierError) as info:
        await TelegramNotifier(TOKEN).send("1", Notification("s", "b"))
    err = info.value
    assert TOKEN not in str(err)
    assert TOKEN not in repr(err)
    assert err.__cause__ is None
    assert err.__suppress_context__


@respx.mock
async def test_long_message_is_split():
    route = respx.post(URL).respond(200, json={"ok": True})
    body = "\n".join(f"line {i} " + "x" * 90 for i in range(200))  # ~20k chars
    await TelegramNotifier(TOKEN).send("1", Notification("subject", body))
    import json

    texts = [json.loads(c.request.content)["text"] for c in route.calls]
    assert len(texts) > 1
    assert all(len(t) <= MAX_MESSAGE_LENGTH for t in texts)
    assert texts[0].startswith("subject\n\nline 0")
    assert "\n".join(texts) == f"subject\n\n{body}"


def test_split_text_hard_cuts_overlong_line():
    parts = split_text("a" * 10 + "\n" + "b" * 25, limit=10)
    assert all(len(p) <= 10 for p in parts)
    assert "".join(parts).replace("\n", "") == "a" * 10 + "b" * 25


def test_split_text_short_text_unchanged():
    assert split_text("hello\n\nworld") == ["hello\n\nworld"]


GET_ME = f"https://api.telegram.org/bot{TOKEN}/getMe"
GET_UPDATES = f"https://api.telegram.org/bot{TOKEN}/getUpdates"


@respx.mock
async def test_get_me_returns_the_bot_record():
    route = respx.post(GET_ME).respond(
        200, json={"ok": True, "result": {"id": 7, "username": "torbot"}}
    )
    assert (await TelegramNotifier(TOKEN).get_me())["username"] == "torbot"
    assert route.call_count == 1


@respx.mock
async def test_get_updates_sends_offset_timeout_and_message_filter():
    import json

    update = {"update_id": 5, "message": {"text": "/start x", "chat": {"id": 1}}}
    route = respx.post(GET_UPDATES).respond(200, json={"ok": True, "result": [update, "junk"]})
    result = await TelegramNotifier(TOKEN).get_updates(6, 25)
    assert result == [update]  # non-objects are dropped
    payload = json.loads(route.calls[0].request.content)
    assert payload == {"timeout": 25, "allowed_updates": ["message"], "offset": 6}
    await TelegramNotifier(TOKEN).get_updates(None, 0)
    assert "offset" not in json.loads(route.calls[-1].request.content)


@respx.mock
async def test_get_updates_conflict_is_its_own_error():
    from tor_finder.notifiers.telegram import TelegramConflictError

    respx.post(GET_UPDATES).respond(
        409,
        json={"ok": False, "description": "Conflict: can't use getUpdates while webhook is active"},
    )
    with pytest.raises(TelegramConflictError) as info:
        await TelegramNotifier(TOKEN).get_updates(None, 25)
    assert isinstance(info.value, NotifierError) and TOKEN not in str(info.value)


@respx.mock
@pytest.mark.parametrize("method", ["get_me", "get_updates"])
async def test_new_methods_never_leak_the_token(method):
    url = GET_ME if method == "get_me" else GET_UPDATES
    args = () if method == "get_me" else (None, 1)
    respx.post(url).mock(side_effect=httpx.ConnectError(f"cannot connect to {url}"))
    with pytest.raises(NotifierError) as info:
        await getattr(TelegramNotifier(TOKEN), method)(*args)
    assert TOKEN not in str(info.value) and TOKEN not in repr(info.value.__cause__)
    respx.post(url).respond(401, json={"ok": False, "description": "Unauthorized"})
    with pytest.raises(NotifierError) as info:
        await getattr(TelegramNotifier(TOKEN), method)(*args)
    assert "Unauthorized" in str(info.value) and TOKEN not in str(info.value)
    respx.post(url).respond(200, text="<html>not json</html>")
    with pytest.raises(NotifierError):
        await getattr(TelegramNotifier(TOKEN), method)(*args)


@respx.mock
async def test_unexpected_result_shapes_are_errors():
    respx.post(GET_ME).respond(200, json={"ok": True, "result": []})
    with pytest.raises(NotifierError):
        await TelegramNotifier(TOKEN).get_me()
    respx.post(GET_UPDATES).respond(200, json={"ok": True, "result": {}})
    with pytest.raises(NotifierError):
        await TelegramNotifier(TOKEN).get_updates(None, 1)


@respx.mock
async def test_long_poll_uses_a_client_timeout_longer_than_the_poll():
    route = respx.post(GET_UPDATES).respond(200, json={"ok": True, "result": []})
    async with httpx.AsyncClient() as client:
        await TelegramNotifier(TOKEN, client=client).get_updates(None, 25)
    assert route.calls[0].request.extensions["timeout"]["read"] > 25
