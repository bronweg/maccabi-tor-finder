"""The optional doctor filter of a watch: the directory route, the form and the summaries."""

import json
import re
from datetime import timedelta

from test_web_watches import form_for
from web_helpers import NOW, shows, tr

from tor_finder.contracts import DoctorInfo, ProviderError

URL = "/watches/doctors"


def doc(employee_id, name, city="תל אביב", address="הרצל 1"):
    return DoctorInfo(employee_id, name, city, address)


def seed_directory(env):
    env.provider.doctors = {
        "1": [doc("30", "ד״ר גל", "תל אביב"), doc("10", "ד״ר אבי", "תל אביב")],
        "2": [doc("10", "ד״ר אבי", "חיפה", "הנמל 2"), doc("20", "ד״ר בני", "חיפה")],
    }


# ---- the JSON route --------------------------------------------------------------------------


def test_doctors_are_merged_across_cities_deduplicated_by_id_and_sorted_by_name(env):
    seed_directory(env)
    r = env.client.get(URL, params={"specialty": "S1", "city": ["1", "2"]})
    assert r.status_code == 200
    doctors = r.json()["doctors"]
    assert [d["id"] for d in doctors] == ["10", "20", "30"]  # אבי, בני, גל
    avi = doctors[0]
    assert avi == {
        "id": "10",
        "name": "ד״ר אבי",
        "city_name": "תל אביב",  # the first one seen
        "address": "הרצל 1",
        "cities": ["תל אביב", "חיפה"],
    }
    assert doctors[1]["cities"] == ["חיפה"]
    assert env.provider.doctor_calls == [("S1", "1"), ("S1", "2")]


def test_a_repeated_city_is_asked_once(env):
    seed_directory(env)
    r = env.client.get(URL, params={"specialty": "S1", "city": ["1", "1", " 1 "]})
    assert r.status_code == 200 and len(r.json()["doctors"]) == 2
    assert env.provider.doctor_calls == [("S1", "1")]


def test_missing_specialty_or_cities_is_a_400_with_a_translated_error(env):
    for params in (
        {"city": "1"},
        {"specialty": "S1"},
        {"specialty": "  ", "city": "1"},
        {"specialty": "S1", "city": " "},
    ):
        r = env.client.get(URL, params=params)
        assert r.status_code == 400, params
        assert r.json() == {"error": tr("error.doctors_params")}
    env.client.cookies.set("lang", "ru")
    assert env.client.get(URL).json() == {"error": tr("error.doctors_params", "ru")}
    assert env.provider.doctor_calls == []


def test_at_most_ten_cities_per_request(env):
    ten = [str(i) for i in range(10)]
    assert env.client.get(URL, params={"specialty": "S1", "city": ten}).status_code == 200
    r = env.client.get(URL, params={"specialty": "S1", "city": [*ten, "10"]})
    assert r.status_code == 400
    assert r.json() == {"error": tr("error.doctors_cities_max", max=10)}
    assert len(env.provider.doctor_calls) == 10  # the refused request asked nobody


def test_a_provider_error_is_a_502_with_a_translated_json_error(env):
    env.provider.doctors_error = ProviderError("down")
    r = env.client.get(URL, params={"specialty": "S1", "city": "1"})
    assert r.status_code == 502
    assert r.json() == {"error": tr("error.doctors_unavailable")}
    env.provider.doctors_error = None  # and the failure was not cached
    seed_directory(env)
    assert env.client.get(URL, params={"specialty": "S1", "city": "1"}).status_code == 200


def test_results_are_cached_for_ten_minutes_per_specialty_and_city(env):
    seed_directory(env)
    params = {"specialty": "S1", "city": ["1", "2"]}
    first = env.client.get(URL, params=params).json()
    assert env.client.get(URL, params=params).json() == first
    assert len(env.provider.doctor_calls) == 2  # one fetch per city, the repeat came from memory
    env.client.get(URL, params={"specialty": "S1", "city": "1"})
    assert len(env.provider.doctor_calls) == 2
    env.client.get(URL, params={"specialty": "S2", "city": "1"})  # another specialty
    assert len(env.provider.doctor_calls) == 3

    env.now = NOW + timedelta(minutes=9)
    env.client.get(URL, params=params)
    assert len(env.provider.doctor_calls) == 3
    env.now = NOW + timedelta(minutes=11)
    env.provider.doctors["2"].append(doc("40", "ד״ר דן", "חיפה"))
    refreshed = env.client.get(URL, params=params).json()
    assert len(env.provider.doctor_calls) == 5  # S1/1 and S1/2 again
    assert [d["id"] for d in refreshed["doctors"]] == ["10", "20", "30", "40"]


# ---- the form --------------------------------------------------------------------------------


def hidden_doctors(page):
    ul = page[page.index('id="doctor-selected"') :]
    ul = ul[: ul.index("</ul>")]
    return re.findall(
        r'name="doctor_id" value="([^"]*)">\s*<input type="hidden" name="doctor_name" value="([^"]*)"',
        ul,
    )


def test_form_offers_the_doctor_picker_with_its_texts(env):
    env.service.create_profile("Dana")
    page = env.client.get("/watches/new").text
    for key in ("form.doctors_legend", "form.doctors_hint", "form.doctors_load"):
        assert shows(page, key), key
    for key in ("doctors_need", "doctors_loading", "doctors_empty", "doctors_error"):
        assert json.dumps(tr(f"form.{key}"))[1:-1] in page, key  # handed to the script as JSON
    assert page.index('id="city-selected"') < page.index('id="doctor-selected"')
    assert hidden_doctors(page) == []
    assert "/watches/doctors" in page


def test_create_and_edit_round_trip_the_doctors(env):
    env.service.create_profile("Dana")
    data = form_for(env, doctor_id=["10", "20"], doctor_name=["ד״ר אבי", "ד״ר בני"])
    assert env.client.post("/watches", data=data).status_code == 303
    w = env.service.list_watches()[0]
    assert w.doctors == [{"id": "10", "name": "ד״ר אבי"}, {"id": "20", "name": "ד״ר בני"}]

    page = env.client.get(f"/watches/{w.id}/edit").text  # rendered server-side
    assert hidden_doctors(page) == [("10", "ד״ר אבי"), ("20", "ד״ר בני")]

    data = form_for(env, doctor_id=["20"], doctor_name=["ד״ר בני"])
    assert env.client.post(f"/watches/{w.id}", data=data).status_code == 303
    assert env.service.get_watch(w.id).doctors == [{"id": "20", "name": "ד״ר בני"}]

    assert env.client.post(f"/watches/{w.id}", data=form_for(env)).status_code == 303
    assert env.service.get_watch(w.id).doctors == []  # all doctors again


def test_mismatched_doctor_fields_are_a_form_error_that_keeps_the_input(env):
    env.service.create_profile("Dana")
    data = form_for(env, doctor_id=["10", "20"], doctor_name=["ד״ר אבי"])
    r = env.client.post("/watches", data=data)
    assert r.status_code == 400 and shows(r.text, "error.doctors_mismatch")
    assert env.service.list_watches() == []
    assert hidden_doctors(r.text) == [("10", "ד״ר אבי")]


def test_a_validation_error_re_renders_the_form_with_the_chosen_doctors(env):
    env.service.create_profile("Dana")
    data = form_for(env, doctor_id=["10", "x1"], doctor_name=["ד״ר אבי", "ד״ר בני"])
    r = env.client.post("/watches", data=data)
    assert r.status_code == 400 and shows(r.text, "svc.doctor_id")
    assert hidden_doctors(r.text) == [("10", "ד״ר אבי"), ("x1", "ד״ר בני")]
    assert env.service.list_watches() == []

    data = form_for(env, interval_minutes="0", doctor_id=["10"], doctor_name=["ד״ר אבי"])
    r = env.client.post("/watches", data=data)
    assert r.status_code == 400 and hidden_doctors(r.text) == [("10", "ד״ר אבי")]


def test_too_many_doctors_is_refused_with_the_limit_in_the_message(env):
    env.service.create_profile("Dana")
    ids = [str(i) for i in range(21)]
    r = env.client.post(
        "/watches", data=form_for(env, doctor_id=ids, doctor_name=[f"d{i}" for i in ids])
    )
    assert r.status_code == 400 and shows(r.text, "svc.doctors_max", max_doctors=20)


def test_doctor_names_are_escaped_in_the_form(env):
    env.service.create_profile("Dana")
    data = form_for(env, doctor_id=["10"], doctor_name=['"><script>alert(1)</script>'])
    assert env.client.post("/watches", data=data).status_code == 303
    page = env.client.get("/watches/1/edit").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page


# ---- the summaries ---------------------------------------------------------------------------


def test_watch_list_and_dashboard_show_the_chosen_doctors_only_when_there_are_some(env):
    env.service.create_profile("Dana")
    env.client.post("/watches", data=form_for(env))
    for path in ("/", "/watches"):
        assert tr("watches.doctors") not in env.client.get(path).text, path
    env.client.post(
        "/watches/1", data=form_for(env, doctor_id=["10", "20"], doctor_name=["ד״ר אבי", "ד״ר בני"])
    )
    for path in ("/", "/watches"):
        page = env.client.get(path).text
        assert shows(page, "watches.doctors"), path
        assert '<bdi dir="auto">ד״ר אבי</bdi>, <bdi dir="auto">ד״ר בני</bdi>' in page, path
