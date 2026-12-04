from web_helpers import make_offer, shows, tr


def form_for(env, **over):
    profile = env.service.list_profiles()[0] if env.service.list_profiles() else None
    data = {
        "profile_id": str(profile.id) if profile else "",
        "specialty_code": "S1",
        "city": ["1"],
        "visit_type": "any",
        "interval_minutes": "10",
        "enabled": "on",
    }
    data.update(over)
    return data


def test_create_watch_preserves_city_order(env):
    env.service.create_profile("Dana")
    r = env.client.post("/watches", data=form_for(env, city=["3", "1", "2"]))
    assert r.status_code == 303
    w = env.service.list_watches()[0]
    assert [c["code"] for c in w.cities] == ["3", "1", "2"]
    assert [c["name"] for c in w.cities] == ["ירושלים", "תל אביב", "חיפה"]
    assert w.specialty_name == "עיניים"
    page = env.client.get(f"/watches/{w.id}/edit").text
    assert page.index('value="3"') < page.index('value="1"', page.index('id="city-selected"'))
    # reorder through the edit form
    r = env.client.post(
        f"/watches/{w.id}", data=form_for(env, city=["2", "3"], interval_minutes="15")
    )
    assert r.status_code == 303
    w = env.service.get_watch(w.id)
    assert [c["code"] for c in w.cities] == ["2", "3"] and w.interval_minutes == 15


def test_new_watch_form_renders_catalogue(env):
    env.service.create_profile("Dana")
    r = env.client.get("/watches/new")
    assert r.status_code == 200 and "אורתופדיה" in r.text and "חיפה" in r.text


def test_interval_below_minimum_shown_on_form(env):
    env.service.create_profile("Dana")
    r = env.client.post("/watches", data=form_for(env, interval_minutes="0"))
    assert r.status_code == 400 and shows(r.text, "error.interval_min", min=1)
    assert env.service.list_watches() == []


def test_no_cities_shown_on_form(env):
    env.service.create_profile("Dana")
    data = form_for(env)
    del data["city"]
    r = env.client.post("/watches", data=data)
    assert r.status_code == 400 and shows(r.text, "error.city_required")
    assert 'value="S1" selected' in r.text  # form keeps what was entered


def test_service_validation_error_shown(env):
    env.service.create_profile("Dana")
    r = env.client.post("/watches", data=form_for(env, profile_id="999"))
    assert r.status_code == 400 and "not found" in r.text


def test_catalogue_unavailable_message(env):
    env.service.create_profile("Dana")
    env.provider.catalogue_error = True
    r = env.client.get("/watches/new")
    assert r.status_code == 200 and shows(r.text, "error.catalogue")


def test_enable_disable(env):
    _, _, w = env.seed()
    env.client.post(f"/watches/{w.id}/toggle", data={"enabled": "0"})
    assert env.service.get_watch(w.id).enabled is False
    assert tr("btn.enable") in env.client.get("/").text
    env.client.post(f"/watches/{w.id}/toggle", data={"enabled": "1"})
    assert env.service.get_watch(w.id).enabled is True


def test_delete_watch(env):
    _, _, w = env.seed()
    env.client.post(f"/watches/{w.id}/delete")
    assert env.service.list_watches() == []


def test_run_now_creates_finding_on_findings_page(env):
    _, _, w = env.seed()
    env.provider.results["1"] = [make_offer()]
    r = env.client.post(f"/watches/{w.id}/run")
    assert r.status_code == 303 and "new=1" in r.headers["location"]
    assert shows(env.client.get(r.headers["location"]).text, "notice.run_ok", count=1)
    assert len(env.telegram.sent) == 1
    page = env.client.get("/findings").text
    assert "ד״ר כהן" in page and "01.12.2026 09:05" in page
    assert 'href="https://example.test/book"' in page and 'rel="noopener noreferrer"' in page
    assert tr("common.yes") in page
    assert "ד״ר כהן" in env.client.get("/").text


def test_non_https_booking_link_not_rendered_as_link(env):
    _, _, w = env.seed()
    env.provider.results["1"] = [make_offer(url="javascript:alert(1)")]
    env.client.post(f"/watches/{w.id}/run")
    page = env.client.get("/findings").text
    assert "javascript:alert" not in page and tr("common.no_link") in page
    env.provider.results["1"] = [make_offer(url="http://example.test/x", doctor_id="d2")]
    env.client.post(f"/watches/{w.id}/run")
    assert "http://example.test/x" not in env.client.get("/findings").text


def test_cross_origin_post_rejected(env):
    r = env.client.post("/profiles", data={"name": "X"}, headers={"Origin": "http://evil.test"})
    assert r.status_code == 403 and env.service.list_profiles() == []
    r = env.client.post("/profiles", data={"name": "X"}, headers={"Origin": "null"})
    assert r.status_code == 403
    r = env.client.post("/profiles", data={"name": "Y"}, headers={"Origin": "http://testserver"})
    assert r.status_code == 303
    r = env.client.post("/profiles", data={"name": "Z"})  # no Origin header: allowed
    assert r.status_code == 303


def test_state_changing_routes_reject_get(env):
    _, _, w = env.seed()
    for path in (f"/watches/{w.id}/run", f"/watches/{w.id}/delete", f"/watches/{w.id}/toggle"):
        assert env.client.get(path).status_code == 405


def test_interval_field_allows_one_minute_and_explains_the_trade_off(env):
    env.service.create_profile("Dana")
    page = env.client.get("/watches/new").text
    assert 'name="interval_minutes" min="1"' in page and 'value="10"' in page
    assert shows(page, "form.interval_help") and shows(page, "form.interval", min=1)
    r = env.client.post("/watches", data=form_for(env, interval_minutes="1"))
    assert r.status_code == 303 and env.service.list_watches()[0].interval_minutes == 1
