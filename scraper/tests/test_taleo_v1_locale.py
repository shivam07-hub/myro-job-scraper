"""Taleo/SAP v1 REST must ask in the site's own language.

CMA CGM's careers site supports only en_GB. Measured 2026-12-01: the v1 jobs
API returned 0 India jobs for locale en_US and 7 for en_GB, and the job page
at `-en_US` was the site menu (1,582 chars of navigation) while `-en_GB` held
the real description. So the locale drives both the search and the job URL,
and the site's own locale is tried before the en_US fallback.
"""
from __future__ import annotations

from portal_reader import parse_portals
from providers import taleo


class _Response:
    def __init__(self, payload=None, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class _Session:
    def __init__(self) -> None:
        self.headers: dict = {}
        self.bodies: list[dict] = []

    def post(self, url, json=None, **_kwargs):
        self.bodies.append(json)
        if json["locale"] != "en_GB":
            return _Response({"totalJobs": 0, "jobSearchResult": []})
        return _Response({"totalJobs": 1, "jobSearchResult": [{"response": {
            "id": "592062",
            "unifiedStandardTitle": "Customer Care Specialist",
            "unifiedUrlTitle": "Customer-Care-Specialist",
            "jobLocationShort": ["Mumbai, IND "],
        }}]})


def _portal(**extra) -> dict:
    return {
        "company": "CMA CGM", "ats": "taleo",
        "endpoint": "https://jobs.cmacgm-group.com/services/recruiting/v1/jobs",
        "india_only": True, "taleo_v1": True, "taleo_use_location": True, **extra,
    }


def test_search_and_job_page_use_the_portal_locale(monkeypatch) -> None:
    session = _Session()
    tried: list[str] = []

    def fetch_jd(_session, url):
        tried.append(url)
        return "Provide exceptional customer service." if url.endswith("-en_GB") else ""

    monkeypatch.setattr(taleo.requests, "Session", lambda: session)
    monkeypatch.setattr(taleo, "_fetch_jd", fetch_jd)

    jobs = taleo._scrape_taleo_v1(_portal(taleo_locale="en_GB"))

    assert session.bodies[0]["locale"] == "en_GB"
    assert [j["job_id"] for j in jobs] == ["592062"]
    assert jobs[0]["job_url"].endswith("/592062-en_GB")
    assert jobs[0]["raw_jd_text"] == "Provide exceptional customer service."
    assert not any(u.endswith("-en_US") for u in tried)


def test_locale_defaults_to_en_us(monkeypatch) -> None:
    session = _Session()
    monkeypatch.setattr(taleo.requests, "Session", lambda: session)
    monkeypatch.setattr(taleo, "_fetch_jd", lambda _s, _u: "")

    taleo._scrape_taleo_v1(_portal())

    assert session.bodies[0]["locale"] == "en_US"


def test_cma_cgm_routes_to_taleo_v1_in_en_gb() -> None:
    rows = [p for p in parse_portals() if p["company"] == "CMA CGM"]

    assert len(rows) == 1
    portal = rows[0]
    assert portal["ats"] == "taleo"
    assert portal["endpoint"] == "https://jobs.cmacgm-group.com/services/recruiting/v1/jobs"
    assert portal.get("taleo_v1") is True
    assert portal.get("taleo_use_location") is True
    assert portal.get("taleo_locale") == "en_GB"


def test_standard_chartered_searches_in_en_gb() -> None:
    # It posts in en_GB only: en_US answers totalJobs=0, which read as "no jobs".
    [portal] = [p for p in parse_portals() if p["company"] == "Standard Chartered Bank"]
    assert portal["taleo_locale"] == "en_GB"
    assert portal["india_only"] is True
