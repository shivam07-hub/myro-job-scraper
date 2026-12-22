"""PeopleStrong, TurboHire and SenseHQ career boards."""
from __future__ import annotations

import json

import pytest
import requests

import providers.peoplestrong as peoplestrong
import providers.sensehq as sensehq
import providers.turbohire as turbohire
from providers.base import PartialSnapshot, ScrapeReason

ORG = "4d757ba0-3d57-448a-b82c-238ed87ac90f"


class _Response:
    def __init__(self, payload=None, *, status=200, text="", chunks=()):
        self.status_code = status
        self.text = text
        self._payload = payload
        self._chunks = chunks
        self.chunks_read = 0

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)

    def iter_content(self, _size):
        for chunk in self._chunks:
            self.chunks_read += 1
            yield chunk

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


# ── PeopleStrong ─────────────────────────────────────────────────────────────

PS_PORTAL = {"company": "Example", "endpoint": "https://example.peoplestrong.com", "india_only": True}


def _ps_item(n: int, place: str = "India>Gujarat>Surat") -> dict:
    return {
        "jobCode": f"LNT/{n}", "requisitionId": None, "jobTitle": f"Engineer {n}",
        "locationHierarchyComplete": place, "expRange": "3-8 years",
        "jobDetailUrl": f"https://example.peoplestrong.com/job/detail/LNT_{n}",
        "skills": {"mustTohave": [], "goodtohave": ["Piping"]},
    }


def _ps_site(monkeypatch, pages: dict[int, list], total: int, detail=None):
    urls = {"list": [], "detail": []}

    def post(url, **_):
        offset = int(url.split("offset=")[1].split("&")[0])
        urls["list"].append(offset)
        page = pages.get(offset, [])
        return page if isinstance(page, _Response) else _Response({"totalRecords": total, "response": page})

    def get(url, **_):
        urls["detail"].append(url)
        return detail or _Response({"response": {
            "jobDescription": "<p>Lead piping design for hydrocarbon projects across sites.</p>",
            "qualifications": ["BTech"], "FirstName": "Asha", "LastName": "Recruiter",
        }})

    monkeypatch.setattr(peoplestrong.requests, "post", post)
    monkeypatch.setattr(peoplestrong.requests, "get", get)
    return urls


def test_peoplestrong_short_page_mid_list_is_not_the_end(monkeypatch):
    # L&T answers 99 rows for a page of 100 and still has thousands to go.
    pages = {0: [_ps_item(n) for n in range(99)], 100: [_ps_item(n) for n in range(100, 200)], 200: [_ps_item(200)]}
    urls = _ps_site(monkeypatch, pages, total=202)
    result = peoplestrong.PeopleStrongProvider().scrape(PS_PORTAL)
    assert len(result.jobs) == 200
    assert urls["list"][:3] == [0, 100, 200]


def test_peoplestrong_reads_the_real_description_and_not_the_recruiter(monkeypatch):
    urls = _ps_site(monkeypatch, {0: [_ps_item(1)]}, total=1)
    [job] = peoplestrong.PeopleStrongProvider().scrape(PS_PORTAL).jobs
    assert "part=basic,descriprion,skill,qualification" in urls["detail"][0]
    assert job["raw_jd_text"] == (
        "Lead piping design for hydrocarbon projects across sites.\n\nQualifications: BTech"
    )
    assert "Asha" not in json.dumps(job)
    assert (job["min_years_experience"], job["max_years_experience"]) == (3, 8)
    assert "_job_code" not in job


def test_peoplestrong_keeps_only_india_and_never_reads_other_job_pages(monkeypatch):
    urls = _ps_site(monkeypatch, {0: [_ps_item(1), _ps_item(2, "Saudi Arabia>Riyadh>Riyadh")]}, total=2)
    assert [j["job_id"] for j in peoplestrong.PeopleStrongProvider().scrape(PS_PORTAL).jobs] == ["LNT/1"]
    assert len(urls["detail"]) == 1


def test_peoplestrong_failed_later_page_is_not_a_complete_listing(monkeypatch):
    pages = {0: [_ps_item(n) for n in range(100)], 100: _Response(status=503)}
    _ps_site(monkeypatch, pages, total=300)
    with pytest.raises(PartialSnapshot) as caught:
        peoplestrong.PeopleStrongProvider().scrape(PS_PORTAL)
    assert len(caught.value.jobs) == 100


def test_peoplestrong_missing_description_leaves_the_skill_names(monkeypatch):
    _ps_site(monkeypatch, {0: [_ps_item(1)]}, total=1, detail=_Response(status=500))
    [job] = peoplestrong.PeopleStrongProvider().scrape(PS_PORTAL).jobs
    assert (job["raw_jd_text"], job["description_source"]) == ("Piping", "fetch_failed")


@pytest.mark.parametrize("hierarchy, place", [
    ("India>Maharashtra>AMN Tower, Powai", "AMN Tower, Powai, Maharashtra, India"),
    ("India>Maharashtra>Mumbai>Matunga>Lodha Divino>Project Office", "Mumbai, Maharashtra, India"),
    ("Vizag", "Vizag"),
])
def test_peoplestrong_location_keeps_city_and_country(hierarchy, place):
    assert peoplestrong._location({"locationHierarchyComplete": hierarchy}) == place


# ── TurboHire ────────────────────────────────────────────────────────────────

TH_PORTAL = {
    "company": "Example", "endpoint": f"https://example.turbohire.co/careerpage/{ORG}", "india_only": True,
}


def _th_item(n: int, **extra) -> dict:
    return {
        "JobId": f"guid-{n}", "JobIdObfuscated": f"ab%2Fcd{n}", "JobTitle": f"Manager {n}",
        "Location": json.dumps([{"Address": "Bangalore, Karnataka, India", "PlaceId": None}]),
        "PublishedDate": "2026-12-02T09:59:24Z", "Experience": {"MinExp": 6, "MaxExp": 8},
        "JobDescV2": "<p>Short but whole.</p>", "CreatedByEmail": "recruiter@example.com", **extra,
    }


def _th_site(monkeypatch, items, total=None, detail=None):
    calls = []

    class Session:
        def __init__(self):
            self.headers = {}

        def get(self, url, **kwargs):
            if url.endswith("/token/noauth"):
                assert self.headers["Origin"] == "https://example.turbohire.co"
                return _Response({"access_token": "visitor"})
            calls.append(("detail", kwargs["params"]))
            return detail

        def post(self, url, **kwargs):
            calls.append(("list", kwargs["params"]))
            return _Response({"Total": len(items) if total is None else total, "Result": items})

    monkeypatch.setattr(turbohire.requests, "Session", Session)
    return calls


def test_turbohire_lists_public_jobs_only(monkeypatch):
    calls = _th_site(monkeypatch, [_th_item(1)])
    [job] = turbohire.TurboHireProvider().scrape(TH_PORTAL).jobs
    assert calls == [("list", {"orgId": ORG, "pageType": 0})]
    assert job["job_id"] == "guid-1"
    assert job["job_url"] == "https://example.turbohire.co/job/publicjobs/ab%2Fcd1"
    assert job["location_city"] == "Bangalore, Karnataka, India"
    assert job["date_posted"] == "2026-12-02"
    assert (job["min_years_experience"], job["max_years_experience"]) == (6, 8)
    assert "recruiter@example.com" not in json.dumps(job)


def test_turbohire_cut_description_is_completed_without_reading_the_whole_answer(monkeypatch):
    full = "Runs the warehouse \"end to end\". " * 40
    body = b'{"JobTitle":"x","JobDescription":"","JobDescriptionV2":' + json.dumps(full).encode() + b',"More":"'
    detail = _Response(chunks=[body[:200], body[200:], b"z" * 1000, b"z" * 1000])
    calls = _th_site(monkeypatch, [_th_item(1, JobDescV2="R" * 500)], detail=detail)
    [job] = turbohire.TurboHireProvider().scrape(TH_PORTAL).jobs
    assert calls[1] == ("detail", {"jobId": "ab/cd1", "fieldVisibility": "None"})
    assert job["raw_jd_text"].strip() == full.strip()
    assert detail.chunks_read == 2


def test_turbohire_short_listing_is_partial(monkeypatch):
    _th_site(monkeypatch, [_th_item(1)], total=5)
    with pytest.raises(PartialSnapshot):
        turbohire.TurboHireProvider().scrape(TH_PORTAL)


def test_turbohire_drops_jobs_outside_india(monkeypatch):
    _th_site(monkeypatch, [_th_item(1, Location='[{"Address":"Dubai, United Arab Emirates"}]')])
    assert turbohire.TurboHireProvider().scrape(TH_PORTAL).reason is ScrapeReason.NO_JOBS


def test_turbohire_needs_an_org_id():
    portal = {**TH_PORTAL, "endpoint": "https://example.turbohire.co/"}
    assert turbohire.TurboHireProvider().scrape(portal).reason is ScrapeReason.CONFIG_ERROR


# ── SenseHQ ──────────────────────────────────────────────────────────────────

SENSE_PORTAL = {"company": "Marico", "endpoint": "https://marico.sensehq.com/careers", "india_only": True}


def _sense_html(rows, count) -> str:
    data = {"props": {"pageProps": {"jobsData": {"rows": rows, "count": count}}}}
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'


def _sense_row(n: int, **extra) -> dict:
    return {
        "id": n, "title": f"Brand Manager {n}", "location": "CORPORATE CENTRE", "created_on": 1747745446000,
        "description_external": "<p>Runs the brand.</p>", "experience_start": 0, "experience_end": 0, **extra,
    }


def test_sensehq_reads_every_page(monkeypatch):
    rows = [_sense_row(n) for n in range(1, 61)]
    asked = []

    def get(url, params=None, **_):
        asked.append(params["page"])
        return _Response(text=_sense_html(rows[params["page"] * 50:][:50], 60))

    monkeypatch.setattr(sensehq.requests, "get", get)
    jobs = sensehq.SenseHQProvider().scrape(SENSE_PORTAL).jobs
    assert len(jobs) == 60 and asked == [0, 1]
    assert jobs[0]["job_url"] == "https://marico.sensehq.com/careers/jobs/1"
    assert jobs[0]["location_city"] == "Corporate Centre, India"
    assert jobs[0]["date_posted"] == "2025-05-20"
    assert jobs[0]["min_years_experience"] is None   # 0 to 0 is a blank form


def test_sensehq_page_without_a_job_list_is_an_error(monkeypatch):
    monkeypatch.setattr(sensehq.requests, "get", lambda *a, **k: _Response(text="<html>Maintenance</html>"))
    assert sensehq.SenseHQProvider().scrape(SENSE_PORTAL).reason is ScrapeReason.API_BLOCKED
