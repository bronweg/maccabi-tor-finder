from web_helpers import shows, tr


def test_healthz(env):
    r = env.client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["notifiers"] == ["telegram"]


def test_dashboard_empty(env):
    r = env.client.get("/")
    assert r.status_code == 200
    assert shows(r.text, "dash.empty") and shows(r.text, "findings.empty")


def test_dashboard_with_data(env):
    env.seed()
    r = env.client.get("/")
    assert r.status_code == 200
    assert "Dana" in r.text and "עיניים" in r.text and "תל אביב" in r.text
    assert 'dir="auto"' in r.text
    assert "/watches/1/run" in r.text and tr("btn.disable") in r.text
    assert tr("btn.reset") not in r.text  # only shown when failing


def test_dashboard_shows_failing_watch(env):
    env.seed()
    from tor_finder.core.models import Watch

    # An unconfigured provider makes the engine record a ProviderError.

    with env.service._sf() as s:
        s.get(Watch, 1).provider = "nope"
        s.commit()
    env.client.post("/watches/1/run")
    r = env.client.get("/")
    assert tr("status.failing") in r.text and "not configured" in r.text
    assert tr("btn.reset") in r.text
    env.client.post("/watches/1/reset")
    assert env.service.get_watch(1).status == "ok"


def test_profile_create_rename_delete(env):
    r = env.client.post("/profiles", data={"name": "Dana"})
    assert r.status_code == 303
    assert "Dana" in env.client.get("/profiles").text
    pid = env.service.list_profiles()[0].id
    env.client.post(f"/profiles/{pid}", data={"name": "Dina"})
    assert env.service.get_profile(pid).name == "Dina"
    r = env.client.post("/profiles", data={"name": "  "})
    assert r.status_code == 400 and shows(r.text, "error.profile_name")
    env.client.post(f"/profiles/{pid}/delete")
    assert env.service.list_profiles() == []
    page = env.client.get("/profiles").text.lower()  # only a secret *name*, never credentials
    assert 'type="password"' not in page and 'name="password"' not in page


def test_destinations_are_managed_on_the_profile_page(env):
    profile = env.service.create_profile("Dana")
    base = f"/profiles/{profile.id}/channels"
    page = env.client.get("/profiles").text
    assert shows(page, "profiles.dest_none") and "/channels" in page  # the add form
    r = env.client.post(
        base, data={"kind": "email", "target": "a@b.test", "language": "he"}
    )
    assert r.status_code == 303 and "dest_added" in r.headers["location"]
    page = env.client.get("/profiles").text
    assert shows(page, "channel.unconfigured")  # email is not configured on the test server
    assert '<bdi dir="ltr">a@b.test</bdi>' in page and not shows(page, "profiles.dest_none")
    for bad, key in (({"kind": "sms", "target": "1"}, "error.dest_kind"),
                     ({"kind": "email", "target": "nope"}, "error.dest_email"),
                     ({"kind": "telegram", "target": "x"}, "error.dest_telegram"),
                     ({"kind": "email", "target": "A@B.test"}, "error.dest_duplicate"),
                     ({"kind": "email", "target": " "}, "error.dest_empty")):  # fmt: skip
        r = env.client.post(base, data={**bad, "language": "en"})
        assert r.status_code == 400 and shows(r.text, key), bad
        assert '<details class="cred" open>' in r.text  # the add form stays open
    cid = env.service.list_channels()[0].id
    env.client.post(f"{base}/{cid}/toggle", data={"enabled": "0"})
    assert env.service.get_channel(cid).enabled is False
    env.client.post(f"{base}/{cid}/toggle", data={"enabled": "1"})
    assert env.service.get_channel(cid).enabled
    env.client.post(f"{base}/{cid}/delete")
    assert env.service.list_channels() == []


def test_destination_routes_check_the_owner(env):
    a = env.service.create_profile("A")
    b = env.service.create_profile("B")
    ch = env.service.create_channel(a.id, "telegram", "1")
    for action in ("toggle", "delete", "test"):
        r = env.client.post(f"/profiles/{b.id}/channels/{ch.id}/{action}", data={"enabled": "0"})
        assert r.status_code == 404, action
    assert env.service.get_channel(ch.id).enabled and env.telegram.sent == []


def test_destination_test_message(env):
    p = env.service.create_profile("Dana")
    ch = env.service.create_channel(p.id, "telegram", "777")
    r = env.client.post(f"/profiles/{p.id}/channels/{ch.id}/test")
    assert r.status_code == 303 and "test_ok" in r.headers["location"]
    assert env.telegram.sent[0][0] == "777"
    env.telegram.fail = True
    r = env.client.post(f"/profiles/{p.id}/channels/{ch.id}/test")
    assert "test_failed" in r.headers["location"]
    page = env.client.get(r.headers["location"]).text
    assert shows(page, "notice.test_failed") and "cannot deliver to" not in page
    mail = env.service.create_channel(p.id, "email", "a@b.test")
    r = env.client.post(f"/profiles/{p.id}/channels/{mail.id}/test")
    assert "test_unconfigured" in r.headers["location"]


def test_old_channel_urls_redirect_to_profiles_and_the_nav_entry_is_gone(env):
    for path in ("/channels", "/channels/1/edit", "/channels/anything/else"):
        r = env.client.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/profiles", path
    assert 'href="/channels"' not in env.client.get("/").text


def test_unknown_ids_are_404_not_500(env):
    assert env.client.get("/watches/99/edit").status_code == 404
    assert env.client.post("/watches/99/run").status_code == 404
