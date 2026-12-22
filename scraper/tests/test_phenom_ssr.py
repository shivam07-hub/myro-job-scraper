"""Phenom SSR: complete India listings, descriptions and apply links."""
from __future__ import annotations

import json

import pytest
import requests

import providers.phenom_ssr as phenom
from providers.base import ScrapeReason

ENDPOINT = "https://careers.example.com/in/en/search-results?qcountry=India"
JD = "Own the commercial plan for the region. " * 40


class _Response:
    def __init__(self, status=200, text="", payload=None):
        self.status_code = status
        self.text = text
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)


def _portal(**extra) -> dict:
    return {"company": "Example", "ats": "phenom_ssr", "endpoint": ENDPOINT, "india_only": True, **extra}


def _item(n: int, **extra) -> dict:
    return {
        "jobSeqNo": f"SEQ{n}", "jobId": f"P-{n}", "title": f"Manager {n}", "country": "India",
        "location": "Pune, Maharashtra, India", "descriptionTeaser": "Teaser.", "applyUrl": None, **extra,
    }


def _ddo_page(description: str) -> str:
    ddo = {"jobDetail": {"data": {"job": {"title": "x; phApp.experimentData", "description": description}}}}
    return f"<script>phApp.ddo = {json.dumps(ddo)}; phApp.experimentData = {{}};</script>"


def _site(monkeypatch, items, *, page_size=500, detail=None, search=None):
    """A Phenom site: `items` behind /widgets, `detail(url)` behind job pages."""
    calls = {"search": [], "detail": []}

    def post(url, json=None, **_):
        calls["search"].append(json)
        if search is not None:
            return search(json)
        wanted = json["selected_fields"].get("jobCompany")
        rows = [i for i in items if not wanted or i.get("_company") in wanted]
        page = rows[json["from"]:json["from"] + page_size]
        return _Response(payload={"refineSearch": {"totalHits": len(rows), "data": {"jobs": page}}})

    def get(url, **_):
        calls["detail"].append(url)
        return detail(url) if detail else _Response(text=_ddo_page(f"<p>{JD}</p>"))

    monkeypatch.setattr(phenom.requests, "post", post)
    monkeypatch.setattr(phenom.requests, "get", get)
    monkeypatch.setattr(phenom, "_PAGE_SIZE", page_size)
    return calls


def test_job_without_apply_link_keeps_its_own_page_and_description(monkeypatch):
    # Godrej: applyUrl is null and the page has no JobPosting JSON-LD.
    _site(monkeypatch, [_item(1)])
    [job] = phenom.PhenomSSRProvider().scrape(_portal()).jobs
    assert job["job_url"] == "https://careers.example.com/in/en/job/SEQ1"
    assert job["raw_jd_text"].startswith("Own the commercial plan")


def test_unreadable_job_page_still_gives_a_link_and_the_teaser(monkeypatch):
    _site(monkeypatch, [_item(1)], detail=lambda url: _Response(status=503))
    [job] = phenom.PhenomSSRProvider().scrape(_portal()).jobs
    assert job["job_url"] == "https://careers.example.com/in/en/job/SEQ1"
    assert job["raw_jd_text"] == "Teaser."
    assert job["description_source"] == "fetch_failed"


def test_listed_apply_link_wins(monkeypatch):
    _site(monkeypatch, [_item(1, applyUrl="https://example.wd3.myworkdayjobs.com/x/apply")])
    [job] = phenom.PhenomSSRProvider().scrape(_portal()).jobs
    assert job["job_url"] == "https://example.wd3.myworkdayjobs.com/x/apply"


def test_every_page_is_read_with_the_india_filter_and_a_fixed_order(monkeypatch):
    calls = _site(monkeypatch, [_item(n) for n in range(7)], page_size=3)
    jobs = phenom.PhenomSSRProvider().scrape(_portal()).jobs
    assert len(jobs) == 7
    assert [c["from"] for c in calls["search"]] == [0, 3, 6]
    assert all(c["selected_fields"] == {"country": ["India"]} for c in calls["search"])
    assert all(c["sort"] == {"order": "desc", "field": "postedDate"} for c in calls["search"])
    assert {(c["lang"], c["country"]) for c in calls["search"]} == {("en_in", "in")}


def test_overlapping_pages_are_read_again(monkeypatch):
    first = {0: [_item(1), _item(2)], 2: [_item(2), _item(3)]}   # job 4 displaced by a repeat
    second = {0: [_item(1), _item(2)], 2: [_item(3), _item(4)]}
    served = []

    def search(body):
        rows = (first if len(served) < 2 else second)[body["from"]]
        served.append(body["from"])
        return _Response(payload={"refineSearch": {"totalHits": 4, "data": {"jobs": rows}}})

    _site(monkeypatch, [], page_size=2, search=search)
    jobs = phenom.PhenomSSRProvider().scrape(_portal()).jobs
    assert {j["job_id"] for j in jobs} == {"P-1", "P-2", "P-3", "P-4"}
    assert served == [0, 2, 0, 2]


@pytest.mark.parametrize(
    "answer, reason",
    [
        (_Response(status=403), ScrapeReason.API_BLOCKED),
        (_Response(payload={"refineSearch": {"totalHits": 9, "data": {}}}), ScrapeReason.API_BLOCKED),
        (_Response(payload={}), ScrapeReason.API_BLOCKED),
        (_Response(payload={"refineSearch": {"totalHits": 0, "data": {}}}), ScrapeReason.NO_JOBS),
    ],
)
def test_a_board_that_does_not_answer_is_not_an_empty_board(monkeypatch, answer, reason):
    _site(monkeypatch, [], search=lambda body: answer)
    assert phenom.PhenomSSRProvider().scrape(_portal()).reason is reason


def test_shared_board_splits_between_its_employers(monkeypatch):
    items = [_item(1, _company="Blue Dart"), _item(2, _company="DHL Express"), _item(3, _company="Blue Dart")]
    blue_dart = {"country": ["India"], "jobCompany": ["Blue Dart"]}
    _site(monkeypatch, items)
    provider = phenom.PhenomSSRProvider()
    assert {j["job_id"] for j in provider.scrape(_portal(phenom_fields=blue_dart)).jobs} == {"P-1", "P-3"}
    assert {j["job_id"] for j in provider.scrape(_portal(phenom_exclude_fields=blue_dart)).jobs} == {"P-2"}


def test_job_open_in_several_countries_uses_its_india_place(monkeypatch):
    _site(monkeypatch, [
        _item(1, country="Singapore", location="Singapore", multi_location=["Singapore", "Bengaluru, Karnataka, India"]),
        _item(2, country="Singapore", location="Singapore", multi_location=["Singapore"]),
    ])
    [job] = phenom.PhenomSSRProvider().scrape(_portal()).jobs
    assert job["location_city"] == "Bengaluru, Karnataka, India"


def test_json_ld_description_is_used_when_present():
    posting = {"@type": "JobPosting", "description": "<p>From JSON-LD</p>"}
    html = f'<script type="application/ld+json">{json.dumps([posting])}</script>' + _ddo_page("From ddo")
    assert phenom._extract_jd_from_job_page(html) == "From JSON-LD"


def test_locale_prefix_does_not_depend_on_the_search_page_name():
    assert phenom._locale_prefix_from_endpoint("https://x.com/global/en/oliver-wyman-search") == "/global/en"
    assert phenom._locale_prefix_from_endpoint(ENDPOINT) == "/in/en"
