"""Anonymous provider backed by Maccabi's public doctor directory (serguide)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any

import httpx

from tor_finder.contracts import (
    City,
    DoctorInfo,
    Offer,
    ProviderBlockedError,
    ProviderError,
    Specialty,
    VisitType,
)

BASE_URL = "https://serguide.maccabi4u.co.il"
SETTINGS_PATH = "/webapi/api/Settings/hebrew/doctors/001"
SEARCH_PATH = "/webapi/api/SearchPage/GetSearchPageSearch/"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
MAX_PAGES = 100  # safety cap against a bogus NumOfPages


class PublicProvider:
    name = "public"

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        timeout: float = 20.0,
        page_delay: float = 1.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._page_delay = page_delay
        self._sleep = sleep

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def list_cities(self) -> list[City]:
        data = await self._settings()
        return [City(code=str(x["K"]), name=x["V"]) for x in data.get("Cities", [])]

    async def list_specialties(self) -> list[Specialty]:
        data = await self._settings()
        return [Specialty(code=str(x["K"]), name=x["V"]) for x in data.get("Fields", [])]

    async def search(self, specialty_code: str, city_code: str) -> list[Offer]:
        offers: list[Offer] = []
        async for item in self._items(specialty_code, city_code):
            offers.extend(_item_offers(item, city_code))
        return offers

    async def list_doctors(self, specialty_code: str, city_code: str) -> list[DoctorInfo]:
        """Every doctor of the search, with or without a free slot (items lacking an
        ``EmployeeNumber`` are skipped)."""
        doctors: list[DoctorInfo] = []
        async for item in self._items(specialty_code, city_code):
            if item.get("EmployeeNumber") is None or str(item["EmployeeNumber"]) == "":
                continue
            doctors.append(
                DoctorInfo(
                    employee_id=str(item["EmployeeNumber"]),
                    name=_item_name(item),
                    city_name=item.get("CITY_NAME") or "",
                    address=_item_address(item),
                )
            )
        return doctors

    async def _items(self, specialty_code: str, city_code: str) -> AsyncIterator[dict[str, Any]]:
        """The directory items of every result page of one search."""
        selected_tab: Any = None
        page = 1
        num_pages = 1
        while page <= num_pages:
            if page > 1 and self._page_delay > 0:
                await self._sleep(self._page_delay)
            body: dict[str, Any] = {
                "Field": specialty_code,
                "City": city_code,
                "ChapterId": "001",
                "InitiatorCode": "001",
                "IsKosher": 0,
                "IsMobileApplication": 0,
                "PageNumber": page,
                "RequestId": str(uuid.uuid4()),
            }
            if page > 1 and selected_tab is not None:
                body["SelectedTab"] = selected_tab
            payload = await self._post(SEARCH_PATH, body)
            if not payload.get("Success"):
                raise ProviderError("search returned Success=false")
            if page == 1:
                selected_tab = payload.get("SelectedTab")
                num_pages = min(int(payload.get("NumOfPages") or 1), MAX_PAGES)
            for item in payload.get("Items") or []:
                yield item
            page += 1

    async def _settings(self) -> dict[str, Any]:
        payload = await self._post(SETTINGS_PATH, {})
        data = payload.get("Data")
        if not isinstance(data, dict):
            raise ProviderError("settings response has no Data")
        return data

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = await self._client.post(
                BASE_URL + path,
                json=body,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"request failed: {type(exc).__name__}") from exc
        ctype = resp.headers.get("content-type", "").lower()
        head = resp.text[:200].lstrip().lower()
        if "html" in ctype or head.startswith(("<!doctype html", "<html")):
            raise ProviderBlockedError(f"HTML instead of JSON (HTTP {resp.status_code})")
        if resp.status_code >= 400:
            raise ProviderError(f"HTTP {resp.status_code}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ProviderBlockedError("response is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ProviderBlockedError("unexpected JSON shape")
        return payload


# Offer.refs name -> directory item field; used by the member portal to find the doctor.
_REF_FIELDS = (
    ("object_id", "PositionId"),
    ("employee_id", "EmployeeNumber"),
    ("object_type", "OT"),
    ("summons_type", "SUMMONS_TYPE"),
)


def _item_name(item: dict[str, Any]) -> str:
    return " ".join(
        p for p in (item.get("TITEL"), item.get("FIRST_NAME"), item.get("LAST_NAME")) if p
    ).strip()


def _item_address(item: dict[str, Any]) -> str:
    street = " ".join(p for p in (item.get("STREET_NAME"), item.get("HOUSE_NUMBER")) if p)
    return ", ".join(p for p in (street, item.get("CITY_NAME") or "") if p)


def _item_offers(item: dict[str, Any], requested_city: str) -> list[Offer]:
    name = _item_name(item)
    city_name = item.get("CITY_NAME") or ""
    address = _item_address(item)
    url = item.get("DeepLink") or item.get("ZIMUNLINK") or None
    common = {
        "doctor_id": f"{item.get('EmployeeNumber')}-{item.get('PositionId')}",
        "doctor_name": name,
        "city_code": str(item.get("CITY_CODE") or requested_city),
        "city_name": city_name,
        "address": address,
        "booking_url": url,
        "source": "public",
    }
    refs = {
        name: str(item[key])
        for name, key in _REF_FIELDS
        if item.get(key) is not None and str(item[key]) != ""
    }
    out: list[Offer] = []
    for key, visit in (
        ("CLOSEST_APPOINMENT_DATE", VisitType.CLINIC),
        ("VIRTUAL_CLOSEST_APPOINMENT_DATE", VisitType.REMOTE),
    ):
        raw = item.get(key)
        if not raw:
            continue
        try:
            slot = datetime.fromisoformat(raw)
        except (TypeError, ValueError) as exc:
            raise ProviderError(f"bad date in {key}") from exc
        out.append(Offer(visit_type=visit, slots=(slot,), refs=dict(refs), **common))
    return out
