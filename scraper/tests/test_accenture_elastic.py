"""Interface tests for AccentureElasticProvider — full inline JDs + slicing past 10k."""
from __future__ import annotations

import pytest
import requests

from providers.accenture_elastic import (
    AccentureElasticProvider,
    DESCRIPTION_PARSER,
    parse_accenture_doc,
    scrape_accenture_elastic,
)
from providers.base import PartialSnapshot, ScrapeReason


_PORTAL = {
    "company": "Accenture",
    "ats": "accenture_elastic",
    "endpoint": "https://www.accenture.com/api/accenture/elastic/findjobs",
    "industry": "IT Services",
    "india_only": True,
}


def _doc(req_id: str, city: str = "Bengaluru", *, country: str = "India") -> dict:
    return {
        "requisitionId": req_id,
        "title": f"Role {req_id}",
        "country": country,
        "location": [city],
        "jobDetailUrl": f"https://www.accenture.com/{{0}}/careers/jobdetails?id={req_id}_en",
        "jobDescription": "<p>Build scalable cloud systems for clients.</p>",
        "qualification": "<p>B.Tech / 5+ years of experience.</p>",
        "businessArea": "Technology",
        "updateDate": "2026-12-23T03:16:41.943-08:00",
    }


def test_parse_accenture_doc_builds_full_jd_and_substitutes_locale() -> None:
    record = parse_accenture_doc(_doc("R00383132", "New Delhi"), _PORTAL)
    assert record is not None
    assert record["job_id"] == "R00383132"
    assert record["job_url"] == "https://www.accenture.com/in-en/careers/jobdetails?id=R00383132_en"
    assert record["location_city"] == "New Delhi, India"
    assert record["locations"] == ["New Delhi, India"]
    assert "Build scalable cloud systems" in record["raw_jd_text"]
    assert "Qualifications" in record["raw_jd_text"]
    assert "5+ years of experience" in record["raw_jd_text"]
    assert record["description_source"] == "fetched"
    assert record["description_parser"] == DESCRIPTION_PARSER


def test_parse_accenture_doc_filters_non_india() -> None:
    assert parse_accenture_doc(_doc("R001", "London", country="United Kingdom"), _PORTAL) is None


def test_uncapped_run_slices_past_elastic_window_and_deduplicates_cities() -> None:
    calls: list[tuple[int, int, list[dict]]] = []

    def fake_query(start: int, size: int, filters: list[dict]) -> dict:
        calls.append((start, size, filters))
        if not filters:
            return {
                "totalHits": {"total": 10000, "overMaxHits": "True"},
                "data": [_doc("R_ROOT")],
                "aggregations": [
                    {
                        "fieldName": "location.keyword",
                        "items": [
                            {"term": "Bengaluru", "count": 11025},
                            {"term": "Pune", "count": 2},
                        ],
                    }
                ],
            }
        if filters == [{"fieldName": "location.keyword", "items": ["Bengaluru"], "multiSelect": False}]:
            return {
                "totalHits": {"total": 10000, "overMaxHits": "True"},
                "data": [],
                "aggregations": [
                    {
                        "fieldName": "yearsOfExperience.keyword",
                        "items": [
                            {"term": "Experience: 0-2 years", "count": 1},
                            {"term": "Experience: 2-5 years", "count": 1},
                        ],
                    }
                ],
            }
        if len(filters) == 2 and filters[1]["items"] == ["Experience: 0-2 years"]:
            return {"totalHits": {"total": 1, "overMaxHits": "False"}, "data": [_doc("R_BLR_1", "Bengaluru")]}
        if len(filters) == 2 and filters[1]["items"] == ["Experience: 2-5 years"]:
            return {"totalHits": {"total": 1, "overMaxHits": "False"}, "data": [_doc("R_BLR_2", "Bengaluru")]}
        if filters == [{"fieldName": "location.keyword", "items": ["Pune"], "multiSelect": False}]:
            # R_BLR_1 appears in both Bengaluru and Pune -> must deduplicate cleanly.
            return {
                "totalHits": {"total": 2, "overMaxHits": "False"},
                "data": [_doc("R_BLR_1", "Pune"), _doc("R_PUNE_1", "Pune")],
            }
        raise AssertionError(f"unexpected filters: {filters}")

    jobs = scrape_accenture_elastic(_PORTAL, max_jobs=None, query=fake_query)
    assert [j["job_id"] for j in jobs] == ["R_BLR_1", "R_BLR_2", "R_PUNE_1"]
    assert all(j["raw_jd_text"] for j in jobs)


def test_bounded_cap_reads_single_pass_without_slicing() -> None:
    seen_filters: list[list[dict]] = []

    def fake_query(start: int, size: int, filters: list[dict]) -> dict:
        seen_filters.append(filters)
        return {
            "totalHits": {"total": 10000, "overMaxHits": "True"},
            "data": [_doc("R1"), _doc("R2"), _doc("R3")],
            "aggregations": [
                {"fieldName": "location.keyword", "items": [{"term": "Bengaluru", "count": 11025}]}
            ],
        }

    jobs = scrape_accenture_elastic(_PORTAL, max_jobs=2, query=fake_query)
    assert [j["job_id"] for j in jobs] == ["R1", "R2"]
    assert seen_filters == [[]]


def test_a_job_missing_here_is_never_closed(monkeypatch) -> None:
    """1 in 8 jobs open on Accenture's Workday is not in this index. A run marked
    whole would have closed 2,376 live jobs on 2026-12-24."""
    monkeypatch.setattr(
        "providers.accenture_elastic._post_query",
        lambda *_args, **_kwargs: {"totalHits": {"total": 1, "overMaxHits": "False"}, "data": [_doc("R1")]},
    )

    result = AccentureElasticProvider().scrape(_PORTAL)

    assert result.reason == ScrapeReason.SUCCESS
    assert [job["listing_truncated"] for job in result.jobs] == [True]


def test_mid_run_failure_raises_partial_snapshot() -> None:
    def fake_query(start: int, size: int, filters: list[dict]) -> dict:
        if not filters:
            return {
                "totalHits": {"total": 10000, "overMaxHits": "True"},
                "data": [],
                "aggregations": [
                    {
                        "fieldName": "location.keyword",
                        "items": [
                            {"term": "Pune", "count": 1},
                            {"term": "Mumbai", "count": 1},
                        ],
                    }
                ],
            }
        if filters[0]["items"] == ["Pune"]:
            return {"totalHits": {"total": 1, "overMaxHits": "False"}, "data": [_doc("R_PUNE", "Pune")]}
        raise requests.ConnectionError("network drop")

    with pytest.raises(PartialSnapshot) as exc_info:
        scrape_accenture_elastic(_PORTAL, max_jobs=None, query=fake_query)
    assert [j["job_id"] for j in exc_info.value.jobs] == ["R_PUNE"]


def test_provider_returns_api_blocked_on_first_request_failure(monkeypatch) -> None:
    def fail_post(*args, **kwargs):
        raise requests.ConnectionError("blocked")

    monkeypatch.setattr("providers.accenture_elastic.requests.post", fail_post)
    result = AccentureElasticProvider().scrape(_PORTAL, max_jobs=5)
    assert result.reason == ScrapeReason.API_BLOCKED
