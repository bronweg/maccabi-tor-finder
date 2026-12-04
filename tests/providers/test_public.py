import copy
import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx

from tor_finder.contracts import (
    AppointmentProvider,
    ProviderBlockedError,
    ProviderError,
    VisitType,
)
from tor_finder.providers import PublicProvider
from tor_finder.providers.public import BASE_URL, SEARCH_PATH, SETTINGS_PATH

FIX = Path(__file__).parent.parent / "fixtures"


def _load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


@pytest.fixture
def settings():
    return _load("serguide_settings.json")


@pytest.fixture
def page1():
    return _load("serguide_search.json")


async def _noop_sleep(_):
    return None


@pytest.fixture
async def provider():
    async with httpx.AsyncClient() as client:
        yield PublicProvider(client, page_delay=0.5, sleep=_noop_sleep)


def test_protocol():
    assert isinstance(PublicProvider(), AppointmentProvider)
    assert PublicProvider.name == "public"


@respx.mock
async def test_cities_and_specialties(provider, settings):
    route = respx.post(BASE_URL + SETTINGS_PATH).respond(json=settings)
    cities = await provider.list_cities()
    specs = await provider.list_specialties()
    assert len(cities) == len(settings["Data"]["Cities"])
    assert any(c.code == "5000" for c in cities)
    assert any(s.code == "053" for s in specs)
    assert json.loads(route.calls[0].request.content) == {}
    assert route.calls[0].request.headers["accept"] == "application/json"
    assert "Mozilla" in route.calls[0].request.headers["user-agent"]


@respx.mock
async def test_single_page_offers(provider, page1):
    page1["NumOfPages"] = 1
    route = respx.post(BASE_URL + SEARCH_PATH).respond(json=page1)
    offers = await provider.search("053", "5000")
    assert route.call_count == 1
    body = json.loads(route.calls[0].request.content)
    assert body["Field"] == "053" and body["City"] == "5000" and body["PageNumber"] == 1
    assert "SelectedTab" not in body
    assert body["RequestId"]

    first = page1["Items"][0]
    doc_id = f"{first['EmployeeNumber']}-{first['PositionId']}"
    mine = [o for o in offers if o.doctor_id == doc_id]
    assert {o.visit_type for o in mine} == {VisitType.CLINIC, VisitType.REMOTE}
    clinic = next(o for o in mine if o.visit_type is VisitType.CLINIC)
    assert clinic.slots == (datetime(2026, 11, 23, 17, 40),)
    assert clinic.source == "public"
    assert clinic.booking_url == first["DeepLink"]
    assert clinic.city_code == "5000"
    assert clinic.refs == {
        "object_id": str(first["PositionId"]),
        "employee_id": str(first["EmployeeNumber"]),
        "object_type": str(first["OT"]),
        "summons_type": str(first["SUMMONS_TYPE"]),
    }
    remote = next(o for o in mine if o.visit_type is VisitType.REMOTE)
    assert remote.refs == clinic.refs
    assert first["LAST_NAME"] in clinic.doctor_name and first["TITEL"] in clinic.doctor_name
    assert first["STREET_NAME"] in clinic.address and first["HOUSE_NUMBER"] in clinic.address
    assert first["CITY_NAME"] in clinic.address

    # items 5..10 have no virtual date -> exactly one offer; items 1..4 have two
    expected = sum(
        (i["CLOSEST_APPOINMENT_DATE"] is not None)
        + (i["VIRTUAL_CLOSEST_APPOINMENT_DATE"] is not None)
        for i in page1["Items"]
    )
    assert len(offers) == expected == 14
    no_virtual = page1["Items"][5]
    ids = [o for o in offers if o.doctor_id.startswith(str(no_virtual["EmployeeNumber"]))]
    assert [o.visit_type for o in ids] == [VisitType.CLINIC]


@respx.mock
async def test_booking_url_fallback_and_none(provider, page1):
    page1["NumOfPages"] = 1
    page1["Items"] = page1["Items"][:2]
    page1["Items"][0]["DeepLink"] = None
    page1["Items"][1]["DeepLink"] = None
    page1["Items"][1]["ZIMUNLINK"] = None
    respx.post(BASE_URL + SEARCH_PATH).respond(json=page1)
    offers = await provider.search("053", "5000")
    urls = {o.doctor_id: o.booking_url for o in offers}
    assert (
        urls[f"{page1['Items'][0]['EmployeeNumber']}-{page1['Items'][0]['PositionId']}"]
        == (page1["Items"][0]["ZIMUNLINK"])
    )
    assert urls[f"{page1['Items'][1]['EmployeeNumber']}-{page1['Items'][1]['PositionId']}"] is None


@respx.mock
async def test_multi_page(page1):
    delays = []

    async def sleep(s):
        delays.append(s)

    page1["NumOfPages"] = 2
    page1["SelectedTab"] = "1"
    page2 = copy.deepcopy(page1)
    for n, item in enumerate(page2["Items"]):
        item["EmployeeNumber"] = 1000 + n
    route = respx.post(BASE_URL + SEARCH_PATH).mock(
        side_effect=[httpx.Response(200, json=page1), httpx.Response(200, json=page2)]
    )
    async with httpx.AsyncClient() as client:
        p = PublicProvider(client, page_delay=0.25, sleep=sleep)
        offers = await p.search("053", "5000")
    assert len(offers) == 28
    assert len({o.doctor_id for o in offers}) == 20
    b1, b2 = (json.loads(c.request.content) for c in route.calls)
    assert b1["PageNumber"] == 1 and "SelectedTab" not in b1
    assert b2["PageNumber"] == 2 and b2["SelectedTab"] == "1"
    assert b1["RequestId"] != b2["RequestId"]
    assert delays == [0.25]


@respx.mock
async def test_html_is_blocked(provider):
    respx.post(BASE_URL + SEARCH_PATH).respond(
        200, html="<!DOCTYPE html><html><body>Radware</body></html>"
    )
    with pytest.raises(ProviderBlockedError):
        await provider.search("053", "5000")


@respx.mock
async def test_unparseable_is_blocked(provider):
    respx.post(BASE_URL + SETTINGS_PATH).respond(200, content=b"not json at all")
    with pytest.raises(ProviderBlockedError):
        await provider.list_cities()


@respx.mock
async def test_http_500(provider):
    respx.post(BASE_URL + SEARCH_PATH).respond(500, json={"error": "x"})
    with pytest.raises(ProviderError) as ei:
        await provider.search("053", "5000")
    assert not isinstance(ei.value, ProviderBlockedError)


@respx.mock
async def test_success_false(provider, page1):
    page1["Success"] = False
    respx.post(BASE_URL + SEARCH_PATH).respond(json=page1)
    with pytest.raises(ProviderError):
        await provider.search("053", "5000")


@respx.mock
async def test_timeout_is_provider_error(provider):
    respx.post(BASE_URL + SEARCH_PATH).mock(side_effect=httpx.ReadTimeout("t"))
    with pytest.raises(ProviderError):
        await provider.search("053", "5000")


@respx.mock
async def test_refs_skip_missing_values(provider, page1):
    page1["NumOfPages"] = 1
    page1["Items"] = page1["Items"][:1]
    page1["Items"][0]["OT"] = None
    page1["Items"][0]["SUMMONS_TYPE"] = ""
    respx.post(BASE_URL + SEARCH_PATH).respond(json=page1)
    offers = await provider.search("053", "5000")
    assert set(offers[0].refs) == {"object_id", "employee_id"}


# ---- list_doctors ----------------------------------------------------------------------------


@respx.mock
async def test_list_doctors_includes_doctors_without_a_free_slot(provider, page1):
    page1["NumOfPages"] = 1
    quiet = page1["Items"][4]  # has no appointment at all after this edit
    quiet["CLOSEST_APPOINMENT_DATE"] = None
    quiet["VIRTUAL_CLOSEST_APPOINMENT_DATE"] = None
    route = respx.post(BASE_URL + SEARCH_PATH).respond(json=page1)

    doctors = await provider.list_doctors("053", "5000")
    offers = await provider.search("053", "5000")

    quiet_id = str(quiet["EmployeeNumber"])
    assert quiet_id in {d.employee_id for d in doctors}
    assert quiet_id not in {o.refs["employee_id"] for o in offers}  # search never sees her
    assert len(doctors) == len(page1["Items"]) == 10
    body = json.loads(route.calls[0].request.content)
    assert body["Field"] == "053" and body["City"] == "5000" and body["PageNumber"] == 1


@respx.mock
async def test_list_doctors_fields_match_the_offer_fields(provider, page1):
    page1["NumOfPages"] = 1
    respx.post(BASE_URL + SEARCH_PATH).respond(json=page1)
    doctors = await provider.list_doctors("053", "5000")
    offers = await provider.search("053", "5000")
    first = page1["Items"][0]
    info = next(d for d in doctors if d.employee_id == str(first["EmployeeNumber"]))
    offer = next(o for o in offers if o.refs["employee_id"] == info.employee_id)
    assert isinstance(info.employee_id, str)
    assert (info.name, info.city_name, info.address) == (
        offer.doctor_name,
        offer.city_name,
        offer.address,
    )
    assert first["LAST_NAME"] in info.name and first["TITEL"] in info.name


@respx.mock
async def test_list_doctors_skips_items_without_an_employee_number(provider, page1):
    page1["NumOfPages"] = 1
    page1["Items"] = page1["Items"][:3]
    del page1["Items"][0]["EmployeeNumber"]
    page1["Items"][1]["EmployeeNumber"] = None
    respx.post(BASE_URL + SEARCH_PATH).respond(json=page1)
    doctors = await provider.list_doctors("053", "5000")
    assert [d.employee_id for d in doctors] == [str(page1["Items"][2]["EmployeeNumber"])]


@respx.mock
async def test_list_doctors_walks_every_page_like_search(page1):
    delays = []

    async def sleep(s):
        delays.append(s)

    page1["NumOfPages"] = 2
    page1["SelectedTab"] = "1"
    page2 = copy.deepcopy(page1)
    for n, item in enumerate(page2["Items"]):
        item["EmployeeNumber"] = 1000 + n
    route = respx.post(BASE_URL + SEARCH_PATH).mock(
        side_effect=[httpx.Response(200, json=page1), httpx.Response(200, json=page2)]
    )
    async with httpx.AsyncClient() as client:
        p = PublicProvider(client, page_delay=0.25, sleep=sleep)
        doctors = await p.list_doctors("053", "5000")
    assert len(doctors) == 20 and len({d.employee_id for d in doctors}) == 20
    b1, b2 = (json.loads(c.request.content) for c in route.calls)
    assert b2["PageNumber"] == 2 and b2["SelectedTab"] == "1" and "SelectedTab" not in b1
    assert delays == [0.25]


@respx.mock
async def test_list_doctors_errors_are_provider_errors(provider, page1):
    page1["Success"] = False
    respx.post(BASE_URL + SEARCH_PATH).respond(json=page1)
    with pytest.raises(ProviderError):
        await provider.list_doctors("053", "5000")
