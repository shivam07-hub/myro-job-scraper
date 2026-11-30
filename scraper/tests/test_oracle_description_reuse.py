"""Oracle postings reuse the last complete run's description (Kotak: ~10,000 detail calls a run)."""
from __future__ import annotations

from datetime import date

import pytest

import providers.generic_json as generic_json
from providers._description_reuse import DescriptionReuse, _Cached

URL = (
    "https://hcbt.fa.em2.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    "?onlyData=true&finder=findReqs;siteNumber=CX_1001,limit=100,sortBy=POSTING_DATES_DESC"
)
PORTAL = {"company": "Kotak Mahindra Bank", "ats": "oracle", "oracle_nested": True,
          "india_only": True, "industry": "BFSI", "endpoint": URL}
BANKER = "Serve walk-in customers and open savings accounts at the branch. " * 4
PLACE = "Thane, Maharashtra, India"


def _page(*ids):
    return {"items": [{"requisitionList": [
        {"Id": i, "Title": "Personal Banker-Inbound", "PrimaryLocation": PLACE, "ShortDescriptionStr": ""}
        for i in ids
    ]}]}


@pytest.fixture
def calls(monkeypatch):
    seen = {"detail": 0, "html": 0, "detail_result": BANKER}

    def detail(host, site, jid, headers):
        seen["detail"] += 1
        return seen["detail_result"]

    def html(host, site, jid):
        seen["html"] += 1
        return ""

    monkeypatch.setattr(generic_json, "_fetch_oracle_detail_jd", detail)
    monkeypatch.setattr(generic_json, "_fetch_oracle_html_jd", html)
    return seen


def _reuse(cached):
    return DescriptionReuse(cached, parser=generic_json.ORACLE_DESCRIPTION_PARSER, today=date(2026, 11, 30))


def test_without_a_cache_every_posting_is_read(calls):
    jobs = generic_json._parse_json_response(_page("1", "2"), PORTAL, URL, reuse=_reuse({}))
    assert calls["detail"] == 2
    assert [j["description_source"] for j in jobs] == ["fetched", "fetched"]
    assert calls["html"] == 0
    assert all(j["description_parser"] == "oracle/1" for j in jobs)


def test_known_postings_skip_the_detail_call(calls, monkeypatch):
    monkeypatch.setattr("providers._description_reuse._due", lambda *a: False)
    cached = {i: _Cached("personal banker-inbound", PLACE.lower(), BANKER) for i in ("1", "2")}
    jobs = generic_json._parse_json_response(_page("1", "2"), PORTAL, URL, reuse=_reuse(cached))
    assert (calls["detail"], calls["html"]) == (0, 0)
    assert [j["raw_jd_text"] for j in jobs] == [BANKER, BANKER]
    assert [j["description_source"] for j in jobs] == ["cached", "cached"]


def test_a_known_empty_page_is_not_fetched_twice_a_run(calls, monkeypatch):
    # Kotak: a third of postings have no description; each used to cost a
    # detail call and a page fetch on every run.
    monkeypatch.setattr("providers._description_reuse._due", lambda *a: False)
    cached = {"1": _Cached("personal banker-inbound", PLACE.lower(), "")}
    jobs = generic_json._parse_json_response(_page("1"), PORTAL, URL, reuse=_reuse(cached))
    assert (calls["detail"], calls["html"]) == (0, 0)
    assert jobs[0]["raw_jd_text"] == "" and jobs[0]["description_source"] == "cached"


def test_new_postings_of_a_shared_role_need_one_detail_call(calls):
    cached = {f"old-{i}": _Cached("personal banker-inbound", "mumbai", BANKER) for i in range(5)}
    jobs = generic_json._parse_json_response(_page("7", "8", "9"), PORTAL, URL, reuse=_reuse(cached))
    assert calls["detail"] == 1
    assert [j["description_source"] for j in jobs] == ["fetched", "shared", "shared"]
    assert all(j["raw_jd_text"] == BANKER for j in jobs)


def test_a_failed_detail_read_keeps_the_cached_description(calls, monkeypatch):
    monkeypatch.setattr("providers._description_reuse._due", lambda *a: True)  # refresh slot
    calls["detail_result"] = None  # transport failure
    cached = {"1": _Cached("personal banker-inbound", PLACE.lower(), BANKER)}
    jobs = generic_json._parse_json_response(_page("1", "2"), PORTAL, URL, reuse=_reuse(cached))
    by_id = {j["job_id"]: j for j in jobs}
    assert (by_id["1"]["raw_jd_text"], by_id["1"]["description_source"]) == (BANKER, "cached")
    assert (by_id["2"]["raw_jd_text"], by_id["2"]["description_source"]) == ("", "fetch_failed")


def test_a_genuinely_empty_requisition_is_a_fetched_empty_page(calls):
    calls["detail_result"] = ""
    jobs = generic_json._parse_json_response(_page("1"), PORTAL, URL, reuse=_reuse({}))
    assert calls["html"] == 1
    assert (jobs[0]["raw_jd_text"], jobs[0]["description_source"]) == ("", "fetched")
