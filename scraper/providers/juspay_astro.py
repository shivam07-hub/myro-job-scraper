"""Juspay careers provider.

Juspay's careers page stopped embedding ``jobData`` in its Astro island HTML
and now loads open postings from ``GET https://joinus.juspay.in/api/careerJobOpening``.
Each item carries ``job_id``, ``job_title``, ``job_location``,
``job_description_career``, and ``opening_status``.
"""
from __future__ import annotations

import logging
from urllib.parse import urljoin

import requests

from config import REQUEST_TIMEOUT
from providers.base import ProviderResult, ScrapeReason
from schema import Portal
from utils import is_india, strip_html

_log = logging.getLogger("mirror")

_DEFAULT_API_URL = "https://joinus.juspay.in/api/careerJobOpening?limit=1000"
_DEFAULT_CAREERS_URL = "https://juspay.io/careers"

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


class JuspayAstroProvider:
    key = "juspay_astro"

    def scrape(
        self,
        portal: Portal,
        *,
        max_jobs: int | None = None,
        validate_mode: bool = False,
    ) -> ProviderResult:
        endpoint = (portal.get("endpoint") or _DEFAULT_API_URL).strip()
        if not endpoint.startswith("http"):
            return ProviderResult.error(ScrapeReason.CONFIG_ERROR, "bad_endpoint")
        try:
            r = requests.get(endpoint, headers=_HEADERS, timeout=REQUEST_TIMEOUT)
            if r.status_code != 200:
                return ProviderResult.error(ScrapeReason.API_BLOCKED, f"status_{r.status_code}")
            payload = r.json()
        except requests.Timeout as e:
            _log.warning(f"    [WARN] Juspay fetch timed out: {e}")
            return ProviderResult.error(ScrapeReason.TIMEOUT, str(e))
        except Exception as e:
            _log.warning(f"    [WARN] Juspay fetch failed: {e}")
            return ProviderResult.error(ScrapeReason.API_BLOCKED, str(e))

        jobs = parse_juspay_jobs_payload(payload, portal)
        if max_jobs:
            jobs = jobs[:max_jobs]
        return ProviderResult.success(jobs)


def _field(obj: dict, *names: str) -> str:
    for name in names:
        value = obj.get(name)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            text = str(value).strip()
            if text:
                return text
    return ""


def parse_juspay_jobs_payload(payload: dict | list, portal: Portal) -> list[dict]:
    if isinstance(payload, dict):
        items = payload.get("allJobs") or payload.get("jobs") or []
    elif isinstance(payload, list):
        items = payload
    else:
        items = []

    endpoint = portal.get("endpoint") or _DEFAULT_API_URL
    careers_base = (portal.get("careers_url") or _DEFAULT_CAREERS_URL).rstrip("/") + "/"
    industry = portal.get("industry", "")
    india_only = portal.get("india_only", True)
    jobs: list[dict] = []
    seen: set[str] = set()

    for obj in items:
        if not isinstance(obj, dict):
            continue
        if obj.get("opening_status") is False:
            continue
        job_id = _field(obj, "job_id", "jobId", "job_code", "jobCode", "code", "id")
        title = _field(obj, "job_title", "jobTitle", "title", "name")
        loc = _field(obj, "job_location", "jobLocation", "location", "locations")
        jd = _field(
            obj,
            "job_description_career",
            "job_description",
            "jobDescription",
            "description",
            "descriptionPlain",
            "body",
        )
        if not (job_id and title and loc):
            continue
        if india_only and not is_india(loc):
            continue
        if job_id in seen:
            continue
        seen.add(job_id)

        jobs.append(
            {
                "job_id": job_id,
                "title": title,
                "job_url": urljoin(careers_base, job_id),
                "source_api_url": endpoint,
                "business_unit": _field(obj, "category", "department", "team"),
                "raw_jd_text": strip_html(jd),
                "location_city": loc,
                "date_posted": _field(obj, "postedDate", "createdAt", "updatedAt"),
                "source_platform": "JuspayAPI",
                "industry": industry,
            }
        )
    return jobs
