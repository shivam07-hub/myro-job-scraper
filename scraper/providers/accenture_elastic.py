"""Accenture public careers Elastic search provider.

Accenture's Workday CXS endpoint challenges every per-job detail read with
Cloudflare 429s (leaving thousands of live Accenture jobs without descriptions)
and caps any single listing at 2,000 postings. Accenture's own careers site
(``https://www.accenture.com/api/accenture/elastic/findjobs``) returns full
descriptions, qualifications, cities, and the same ``requisitionId`` values
(``R00...``, numeric IDs) inline in pages of up to 500 jobs without per-job
detail requests.

Because Elasticsearch caps ``startIndex + maxResultSize`` at 10,000
(``totalHits.overMaxHits == "True"``), an uncapped India run slices across the
response's own aggregation buckets (``location.keyword``, then
``yearsOfExperience.keyword`` for cities above the ceiling such as Bengaluru,
with ``areaOfInterestTitle.keyword`` as a further fallback) and deduplicates by
``requisitionId``.

It is not Accenture's whole list. On 2026-12-24 it held 14,142 of 16,117 jobs that
Workday, where people apply, had listed an hour before. So a job missing here may
well be open, and a run from here closes nothing (``listing_truncated``).
"""
from __future__ import annotations

import json
import logging
from typing import Callable

import requests

from config import REQUEST_TIMEOUT
from job_cap import job_limit
from providers._description_reuse import FETCHED
from providers._paginate import Page, paginate
from providers.base import PartialSnapshot, ProviderResult, ScrapeReason
from schema import Portal
from utils import strip_html

_log = logging.getLogger("mirror")

DESCRIPTION_PARSER = "accenture_elastic/1"
_DEFAULT_ENDPOINT = "https://www.accenture.com/api/accenture/elastic/findjobs"
_PAGE_SIZE = 500
# Elasticsearch's max_result_window is 10,000; split any slice near that limit.
_ELASTIC_WINDOW = 10_000
_SLICE_THRESHOLD = 9_500
_SLICE_FIELDS = (
    "location.keyword",
    "yearsOfExperience.keyword",
    "areaOfInterestTitle.keyword",
)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.accenture.com",
    "Referer": "https://www.accenture.com/in-en/careers/jobsearch",
}


def _clean_description(doc: dict) -> str:
    parts: list[str] = []
    desc = strip_html(str(doc.get("jobDescription") or doc.get("jobDescriptionClean") or "")).strip()
    if desc:
        parts.append(desc)
    qual = strip_html(str(doc.get("qualification") or doc.get("qualificationClean") or "")).strip()
    if qual and qual not in desc:
        parts.append(f"Qualifications\n{qual}")
    return "\n\n".join(parts)


def _format_locations(doc: dict, country: str) -> tuple[str, list[str]]:
    raw_locs = doc.get("location")
    cities: list[str] = []
    if isinstance(raw_locs, list):
        cities = [str(c).strip() for c in raw_locs if str(c).strip()]
    elif isinstance(raw_locs, str) and raw_locs.strip():
        cities = [raw_locs.strip()]
    if not cities and doc.get("feedCity"):
        cities = [str(doc["feedCity"]).strip()]

    formatted: list[str] = []
    for city in dict.fromkeys(cities):
        if country and country.lower() not in city.lower():
            formatted.append(f"{city}, {country}")
        else:
            formatted.append(city)
    if not formatted:
        return country or "India", [country or "India"]
    return formatted[0], formatted


def parse_accenture_doc(doc: dict, portal: Portal) -> dict | None:
    if not isinstance(doc, dict):
        return None
    job_id = str(doc.get("requisitionId") or "").strip()
    title = str(doc.get("title") or "").strip()
    if not job_id or not title:
        return None

    country = str(doc.get("country") or "India").strip()
    if portal.get("india_only", True) and country.lower() != "india":
        return None

    primary_loc, all_locs = _format_locations(doc, country)
    detail_url = str(doc.get("jobDetailUrl") or "").replace("{0}", "in-en").strip()
    if not detail_url:
        detail_url = f"https://www.accenture.com/in-en/careers/jobdetails?id={job_id}_en"

    raw_jd = _clean_description(doc)
    return {
        "job_id": job_id,
        "title": title,
        "job_url": detail_url,
        "source_api_url": portal.get("endpoint") or _DEFAULT_ENDPOINT,
        "business_unit": doc.get("businessArea") or doc.get("orgUnitLevel3") or None,
        "raw_jd_text": raw_jd,
        "location_city": primary_loc,
        "locations": all_locs,
        "date_posted": doc.get("updateDate"),
        "source_platform": "AccentureElastic",
        "industry": portal.get("industry", ""),
        "description_source": FETCHED,
        "description_parser": DESCRIPTION_PARSER,
    }


def _over_window(payload: dict) -> bool:
    th = payload.get("totalHits")
    if isinstance(th, dict):
        over = th.get("overMaxHits")
        if over is True or str(over).lower() == "true":
            return True
        total = int(th.get("total") or 0)
        return total >= _SLICE_THRESHOLD
    return False


def _slice_total(payload: dict) -> int | None:
    th = payload.get("totalHits")
    if isinstance(th, dict) and th.get("total") is not None:
        return min(int(th["total"]), _ELASTIC_WINDOW)
    return None


def _aggregation_terms(payload: dict, field_name: str) -> list[tuple[str, int]]:
    for agg in payload.get("aggregations") or []:
        if not isinstance(agg, dict):
            continue
        if agg.get("fieldName") != field_name:
            continue
        items = agg.get("items") or agg.get("buckets") or []
        terms: list[tuple[str, int]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            term = str(item.get("term") or item.get("key") or "").strip()
            count = int(item.get("count") or item.get("doc_count") or 0)
            if term and count > 0:
                terms.append((term, count))
        return terms
    return []


def _post_query(
    endpoint: str,
    *,
    start: int,
    size: int,
    filters: list[dict],
    country: str = "India",
) -> dict:
    form = {
        "startIndex": str(start),
        "maxResultSize": str(size),
        "jobKeyword": "",
        "jobCountry": country,
        "jobLanguage": "en",
        "countrySite": "in-en",
        "sortBy": "2",
        "searchType": "vectorSearch",
        "enableQueryBoost": "true",
        "minScore": "0",
        "getFeedbackJudgmentEnabled": "true",
        "useCleanEmbedding": "true",
        "score": "true",
        "totalHits": "true",
        "debugQuery": "false",
        "jobFilters": json.dumps(filters),
    }
    response = requests.post(
        endpoint,
        files={k: (None, v) for k, v in form.items()},
        headers=_HEADERS,
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("error"):
        raise ValueError(f"accenture elastic error: {payload.get('error') if isinstance(payload, dict) else type(payload).__name__}")
    return payload


def scrape_accenture_elastic(
    portal: Portal,
    *,
    max_jobs: int | None = None,
    query: Callable[..., dict] | None = None,
) -> list[dict]:
    """Fetch Accenture India postings with full inline JDs, slicing past the 10k window."""
    endpoint = (portal.get("endpoint") or _DEFAULT_ENDPOINT).strip()
    country = "India" if portal.get("india_only", True) else ""
    cap = job_limit(max_jobs)
    bounded = max_jobs is not None and max_jobs > 0 and max_jobs <= _SLICE_THRESHOLD
    ask = query or (lambda start, size, filters: _post_query(endpoint, start=start, size=size, filters=filters, country=country))

    jobs: list[dict] = []
    seen: set[str] = set()

    def _consume(docs: list) -> None:
        for doc in docs:
            record = parse_accenture_doc(doc, portal)
            if record and record["job_id"] not in seen:
                seen.add(record["job_id"])
                jobs.append(record)
                if len(jobs) >= cap:
                    return

    def _drain_slice(filters: list[dict], first_payload: dict | None = None) -> None:
        page_size = min(_PAGE_SIZE, max(1, cap - len(jobs))) if bounded else _PAGE_SIZE

        def fetch_page(offset: int) -> Page | None:
            if offset >= _ELASTIC_WINDOW or len(jobs) >= cap:
                return None
            remaining_window = _ELASTIC_WINDOW - offset
            req_size = min(page_size, remaining_window)
            if offset == 0 and first_payload is not None and len(first_payload.get("data") or []) >= min(req_size, _slice_total(first_payload) or req_size):
                payload = first_payload
            else:
                payload = ask(offset, req_size, filters)
            docs = payload.get("data") or []
            total = _slice_total(payload)
            return Page(items=docs, total=total)

        for docs in paginate(fetch_page, start=0, step=page_size):
            _consume(docs)
            if len(jobs) >= cap:
                return

    def _walk(filters: list[dict], depth: int, probe_payload: dict | None = None) -> None:
        if len(jobs) >= cap:
            return
        if bounded:
            _drain_slice(filters, first_payload=probe_payload)
            return

        payload = probe_payload if probe_payload is not None else ask(0, _PAGE_SIZE, filters)
        if not _over_window(payload) or depth >= len(_SLICE_FIELDS):
            _drain_slice(filters, first_payload=payload)
            return

        field_name = _SLICE_FIELDS[depth]
        terms = _aggregation_terms(payload, field_name)
        if not terms:
            _drain_slice(filters, first_payload=payload)
            return

        for term, count in terms:
            if len(jobs) >= cap:
                return
            next_filters = [
                *filters,
                {"fieldName": field_name, "items": [term], "multiSelect": False},
            ]
            if count >= _SLICE_THRESHOLD and depth + 1 < len(_SLICE_FIELDS):
                _walk(next_filters, depth + 1)
            else:
                _drain_slice(next_filters)

    try:
        initial_size = min(_PAGE_SIZE, cap) if bounded else _PAGE_SIZE
        first = ask(0, initial_size, [])
        _walk([], 0, probe_payload=first)
    except (requests.RequestException, ValueError) as exc:
        if jobs:
            raise PartialSnapshot(jobs, f"accenture elastic stopped after {len(jobs)} jobs: {exc}") from exc
        raise

    _log.info("    %s India jobs fetched via Accenture Elastic", len(jobs))
    return jobs[:cap]


class AccentureElasticProvider:
    key = "accenture_elastic"

    def scrape(
        self,
        portal: Portal,
        *,
        max_jobs: int | None = None,
        validate_mode: bool = False,
    ) -> ProviderResult:
        endpoint = (portal.get("endpoint") or _DEFAULT_ENDPOINT).strip()
        if not endpoint.startswith("http"):
            return ProviderResult.error(ScrapeReason.CONFIG_ERROR, "bad_endpoint")
        try:
            jobs = scrape_accenture_elastic(portal, max_jobs=max_jobs)
        except PartialSnapshot:
            raise
        except requests.Timeout as exc:
            _log.warning("    [AccentureElastic] timed out: %s", exc)
            return ProviderResult.error(ScrapeReason.TIMEOUT, str(exc))
        except Exception as exc:
            _log.warning("    [AccentureElastic] failed: %s", exc)
            return ProviderResult.error(ScrapeReason.API_BLOCKED, str(exc))
        for job in jobs:
            job["listing_truncated"] = True
        return ProviderResult.success(jobs)
