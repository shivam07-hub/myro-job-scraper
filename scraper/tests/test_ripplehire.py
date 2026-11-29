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

    def __init__(self, pages: list[list[dict]], fail: dict[int, object] | None = None):
        self.pages = pages
        self.fail = fail or {}
        self.headers: dict = {}
        self.detail_calls = 0

    def get(self, url, params=None, **_):
        if url.endswith("/candidate/candidatejobdetail"):
            self.detail_calls += 1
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

    def install(pages, fail=None):
        holder["session"] = _Session(pages, fail)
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


def test_first_page_failure_is_blocked_not_partial(session):
    session([[_doc(1), _doc(2)]], fail={0: requests.ConnectionError("reset")})
    result = _scrape()
    assert result.reason == ScrapeReason.API_BLOCKED
    assert result.jobs == []
