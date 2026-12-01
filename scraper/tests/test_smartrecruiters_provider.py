"""SmartRecruiters must keep every India posting and read past the first page.

Measured 2026-12-01 across the 10 SmartRecruiters companies: ~930 India jobs
were missing from every run. Two causes:

- The API already filters `country=in`, but the provider re-checked
  `"{city} {country}"` with is_india(). The country is a lowercase ISO code
  (`"in"`), so any city not in our list (Surat, Ludhiana, Coimbatore) was
  dropped. Swiggy lost 41 of its first 100 postings this way.
- Only the first page (limit=100) was ever read. Bosch lists 706 in India.
"""
from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import requests

from providers import smartrecruiters
from providers.base import ScrapeReason

LIST_URL = "https://api.smartrecruiters.com/v1/companies/ACME/postings?country=in&limit=100&offset=0"


class _Response:
    def __init__(self, payload=None, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err

    def json(self):
        return self._payload


def _posting(i: int, city: str = "Surat", country: str = "in") -> dict:
    return {
        "id": f"p{i}",
        "name": f"Role {i}",
        "ref": f"https://api.smartrecruiters.com/v1/companies/ACME/postings/p{i}",
        "location": {"city": city, "country": country, "fullLocation": f"{city}, {country.upper()}"},
        "releasedDate": "2026-11-30T00:00:00.000Z",
    }


def _detail() -> _Response:
    return _Response({
        "jobAd": {"sections": {"jobDescription": {"text": "<p>Own the city launch.</p>"}}},
        "postingUrl": "https://jobs.smartrecruiters.com/ACME/role",
    })


def _install(monkeypatch, pages: dict[int, object], total: int) -> list[int]:
    """pages maps offset -> list of postings, or an exception to raise."""
    offsets: list[int] = []

    def get(url, **_kwargs):
        if "/postings/" in url:
            return _detail()
        offset = int(parse_qs(urlsplit(url).query).get("offset", ["0"])[0])
        offsets.append(offset)
        page = pages.get(offset, [])
        if isinstance(page, Exception):
            raise page
        return _Response({"totalFound": total, "offset": offset, "limit": 100, "content": page})

    monkeypatch.setattr(smartrecruiters.requests, "get", get)
    return offsets


def _portal(**extra) -> dict:
    return {"company": "Acme", "ats": "smartrecruiters", "endpoint": LIST_URL,
            "sr_id": "ACME", "india_only": True, **extra}


def test_keeps_india_postings_in_cities_is_india_does_not_know(monkeypatch) -> None:
    _install(monkeypatch, {0: [_posting(1, "Surat"), _posting(2, "Ludhiana"), _posting(3, "Bengaluru")]}, total=3)

    result = smartrecruiters.SmartRecruitersProvider().scrape(_portal())

    assert result.reason == ScrapeReason.SUCCESS
    assert [j["job_id"] for j in result.jobs] == ["p1", "p2", "p3"]
    assert result.jobs[0]["raw_jd_text"] == "Own the city launch."


def test_still_drops_postings_outside_india(monkeypatch) -> None:
    # no_country_filter tenants list every country, so the India check matters.
    _install(monkeypatch, {0: [_posting(1, "Austin", "us"), _posting(2, "Pune", "in")]}, total=2)

    result = smartrecruiters.SmartRecruitersProvider().scrape(_portal())

    assert [j["job_id"] for j in result.jobs] == ["p2"]


def test_reads_every_page_until_total(monkeypatch) -> None:
    offsets = _install(monkeypatch, {
        0: [_posting(i) for i in range(100)],
        100: [_posting(i) for i in range(100, 150)],
    }, total=150)

    result = smartrecruiters.SmartRecruitersProvider().scrape(_portal())

    assert len(result.jobs) == 150
    assert offsets == [0, 100]


def test_later_page_failure_is_partial(monkeypatch) -> None:
    _install(monkeypatch, {
        0: [_posting(i) for i in range(100)],
        100: requests.ConnectionError("Read timed out"),
    }, total=150)

    result = smartrecruiters.SmartRecruitersProvider().scrape(_portal())

    assert result.reason == ScrapeReason.PARTIAL
    assert len(result.jobs) == 100
    assert "offset 100" in result.fallback_reason


def test_first_page_failure_stays_an_error(monkeypatch) -> None:
    _install(monkeypatch, {0: requests.ConnectionError("Read timed out")}, total=0)

    result = smartrecruiters.SmartRecruitersProvider().scrape(_portal())

    assert result.reason == ScrapeReason.API_BLOCKED
    assert result.jobs == []


def test_cap_stops_paging_early(monkeypatch) -> None:
    offsets = _install(monkeypatch, {
        0: [_posting(i) for i in range(100)],
        100: [_posting(i) for i in range(100, 200)],
    }, total=200)

    result = smartrecruiters.SmartRecruitersProvider().scrape(_portal(), max_jobs=25)

    assert len(result.jobs) == 25
    assert offsets == [0]
