"""RippleHire listing reads fail closed when a later page is lost.

Axis Bank (~10,700 postings over ~215 pages) used to return whatever it had
read when a later page failed, as a complete snapshot. The lifecycle then
closed every posting past the failed page while it was still open.
"""
from __future__ import annotations

import json

import pytest
import requests

import providers.ripplehire as rh
from providers.base import PartialSnapshot, ScrapeReason

PORTAL = {
    "company": "Axis Bank",
    "ats": "ripplehire",
    "ripplehire_host": "axisbank.ripplehire.com",
    "ripplehire_token": "TOKEN",
    "india_only": True,
    "industry": "BFSI",
}
PAGE_SIZE = 2


class _Response:
    def __init__(self, payload: dict | None = None, status: int = 200):
        self._payload = payload or {}
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)

    def json(self):
        return self._payload


def _doc(seq: int) -> dict:
    return {"jobSeq": str(seq), "jobTitle": "Branch:Teller", "locations": "Patratu"}


class _Session:
    """Serves listing pages by number; `fail` maps a page to an exception or status."""

    def __init__(self, pages: list[list[dict]], fail: dict[int, object] | None = None, detail_status: int = 200):
        self.pages = pages
        self.fail = fail or {}
        self.detail_status = detail_status
        self.headers: dict = {}
        self.detail_calls = 0

    def get(self, url, params=None, **_):
        if url.endswith("/candidate/candidatejobdetail"):
            self.detail_calls += 1
            if self.detail_status != 200:
                return _Response({}, status=self.detail_status)
            desc = "<p>" + "Serve customers at the branch counter. " * 5 + "</p>"
            return _Response({"jobVO": {"jobDesc": desc}})
        return _Response({})

    def post(self, url, data=None, **_):
        page = json.loads(data["careerSiteUrlParams"])["page"]
        failure = self.fail.get(page)
        if isinstance(failure, Exception):
            raise failure
        if isinstance(failure, int):
            return _Response({}, status=failure)
        docs = self.pages[page] if page < len(self.pages) else []
        return _Response({"jobVoList": docs})


@pytest.fixture
def session(monkeypatch):
    holder: dict = {}

    def install(pages, fail=None, detail_status=200):
        holder["session"] = _Session(pages, fail, detail_status)
        monkeypatch.setattr(rh.requests, "Session", lambda: holder["session"])
        return holder["session"]

    monkeypatch.setattr(rh, "_PAGE_SIZE", PAGE_SIZE)
    return install


def _scrape():
    return rh.RippleHireProvider().scrape(PORTAL)


def test_complete_read_returns_every_posting(session):
    session([[_doc(1), _doc(2)], [_doc(3)]])
    result = _scrape()
    assert result.reason == ScrapeReason.SUCCESS
    assert [j["job_id"] for j in result.jobs] == ["1", "2", "3"]


def test_lost_connection_on_a_later_page_is_a_partial_snapshot(session):
    session([[_doc(1), _doc(2)], [_doc(3), _doc(4)]], fail={1: requests.ConnectionError("reset")})
    with pytest.raises(PartialSnapshot) as caught:
        _scrape()
    assert [j["job_id"] for j in caught.value.jobs] == ["1", "2"]


def test_server_error_on_a_later_page_is_a_partial_snapshot(session):
    session([[_doc(1), _doc(2)], [_doc(3), _doc(4)]], fail={1: 503})
    with pytest.raises(PartialSnapshot):
        _scrape()


def test_client_error_on_a_later_page_still_ends_the_list(session):
    session([[_doc(1), _doc(2)], [_doc(3), _doc(4)]], fail={1: 404})
    result = _scrape()
    assert result.reason == ScrapeReason.SUCCESS
    assert [j["job_id"] for j in result.jobs] == ["1", "2"]


def _cache(tmp_path, monkeypatch, rows):
    folder = tmp_path / "Axis_Bank" / "Outputs" / "2026_11_29"
    folder.mkdir(parents=True)
    (folder / "jobs.json").write_text(json.dumps(rows))
    (folder / "jobs.complete").write_text("{}")
    monkeypatch.setattr("config.DESCRIPTION_REUSE", True)
    monkeypatch.setattr("config.OUTPUT_BASE", str(tmp_path))
    # Keep every cached posting out of its rolling-refresh slot.
    monkeypatch.setattr("providers._description_reuse._due", lambda *a: False)


def test_known_postings_reuse_their_description_without_a_detail_call(session, tmp_path, monkeypatch):
    s = session([[_doc(1), _doc(2)], [_doc(3)]])
    full = _scrape().jobs
    calls_for_full_read = s.detail_calls
    rows = [
        {"job_id": j["job_id"], "job_title": j["title"], "location_raw": j["location_city"],
         "job_description": j["raw_jd_text"], "source_platform": "RippleHire"}
        for j in full
    ]
    _cache(tmp_path, monkeypatch, rows)
    s = session([[_doc(1), _doc(2)], [_doc(3)]])
    reused = _scrape().jobs
    assert calls_for_full_read == 3 and s.detail_calls == 0
    assert {j["description_source"] for j in reused} == {"cached"}
    strip = lambda j: {k: v for k, v in j.items() if k != "description_source"}
    assert [strip(j) for j in reused] == [strip(j) for j in full]


def test_new_postings_of_a_shared_role_need_one_detail_call(session, tmp_path, monkeypatch):
    s = session([[_doc(1)]])
    text = _scrape().jobs[0]["raw_jd_text"]
    rows = [
        {"job_id": f"old-{i}", "job_title": "Branch:Teller", "location_raw": "Ranchi",
         "job_description": text, "source_platform": "RippleHire"}
        for i in range(5)
    ]
    _cache(tmp_path, monkeypatch, rows)
    s = session([[_doc(10), _doc(11)], [_doc(12), _doc(13)]])
    jobs = _scrape().jobs
    assert s.detail_calls == 1
    assert [j["description_source"] for j in jobs] == ["fetched", "shared", "shared", "shared"]
    assert all(j["raw_jd_text"] == text for j in jobs)


def test_a_failed_detail_read_keeps_the_cached_description(session, tmp_path, monkeypatch):
    s = session([[_doc(1)]])
    text = _scrape().jobs[0]["raw_jd_text"]
    _cache(tmp_path, monkeypatch, [
        {"job_id": "1", "job_title": "Branch:Teller", "location_raw": "Patratu",
         "job_description": text, "source_platform": "RippleHire"},
    ])
    monkeypatch.setattr("providers._description_reuse._due", lambda *a: True)  # refresh slot
    session([[_doc(1), _doc(2)]], detail_status=503)
    jobs = {j["job_id"]: j for j in _scrape().jobs}
    assert (jobs["1"]["raw_jd_text"], jobs["1"]["description_source"]) == (text, "cached")
    # Unknown posting: marked so the next run reads it again instead of
    # trusting "no description" for a week.
    assert (jobs["2"]["raw_jd_text"], jobs["2"]["description_source"]) == ("", "fetch_failed")


def test_first_page_failure_is_blocked_not_partial(session):
    session([[_doc(1), _doc(2)]], fail={0: requests.ConnectionError("reset")})
    result = _scrape()
    assert result.reason == ScrapeReason.API_BLOCKED
    assert result.jobs == []
