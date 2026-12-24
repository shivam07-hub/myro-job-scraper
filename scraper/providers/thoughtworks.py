"""Thoughtworks careers provider.

Thoughtworks retired its public Greenhouse board (`thoughtworks` -> 404) and
serves open roles from ``GET https://www.thoughtworks.com/rest/careersv2/jobs``
with full descriptions at ``/en-in/careers/jobs/{sourceSystemId}``.
"""
from __future__ import annotations

import json
import logging
import re

import requests
from bs4 import BeautifulSoup

from config import REQUEST_TIMEOUT
from providers._description_reuse import DescriptionReuse, Posting, Read
from providers.base import ProviderResult, ScrapeReason
from schema import Portal
from utils import is_india, strip_html

_log = logging.getLogger("mirror")

DESCRIPTION_PARSER = "thoughtworks/1"
_DEFAULT_API_URL = "https://www.thoughtworks.com/rest/careersv2/jobs"
_DETAIL_BASE = "https://www.thoughtworks.com/en-in/careers/jobs"
_MAX_REFUSED_READS = 5

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}
_DETAIL_HEADERS = {
    **_HEADERS,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
_JSONLD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(?P<json>.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)


def _format_location(location: str, country: str) -> str:
    loc = (location or "").strip()
    ctry = (country or "").strip()
    if loc and ctry and ctry.lower() not in loc.lower():
        return f"{loc}, {ctry}"
    return loc or ctry


def parse_thoughtworks_listing_payload(
    payload: dict,
    portal: Portal,
    max_jobs: int | None = None,
) -> list[dict]:
    items = payload.get("jobs") if isinstance(payload, dict) else []
    if not isinstance(items, list):
        return []

    india_only = portal.get("india_only", True)
    endpoint = portal.get("endpoint") or _DEFAULT_API_URL
    industry = portal.get("industry", "")
    out: list[dict] = []
    seen: set[str] = set()

    for item in items:
        if not isinstance(item, dict):
            continue
        country = str(item.get("country") or "").strip()
        raw_loc = str(item.get("location") or "").strip()
        location = _format_location(raw_loc, country)
        if india_only and country.lower() != "india" and not is_india(location):
            continue

        job_id = str(item.get("sourceSystemId") or item.get("id") or "").strip()
        title = str(item.get("name") or item.get("title") or "").strip()
        if not job_id or not title or job_id in seen:
            continue
        seen.add(job_id)

        funcs = item.get("jobFunctions")
        business_unit = (
            ", ".join(str(f).strip() for f in funcs if str(f).strip())
            if isinstance(funcs, list)
            else str(item.get("role") or "").strip() or None
        )
        out.append({
            "job_id": job_id,
            "title": title,
            "job_url": f"{_DETAIL_BASE}/{job_id}",
            "source_api_url": endpoint,
            "business_unit": business_unit or None,
            "raw_jd_text": "",
            "location_city": location,
            "date_posted": item.get("updatedAt"),
            "source_platform": "Thoughtworks",
            "industry": industry,
        })
        if max_jobs and len(out) >= max_jobs:
            break
    return out


def parse_thoughtworks_detail_html(detail_html: str) -> str:
    """Extract the full description from the Thoughtworks AEM job details page."""
    if not detail_html:
        return ""
    soup = BeautifulSoup(detail_html, "html.parser")
    main = soup.select_one(".cmp-job-details__main")
    if main:
        text = strip_html(str(main)).strip()
        if text:
            return text

    for match in _JSONLD_RE.finditer(detail_html):
        try:
            data = json.loads(match.group("json"))
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "JobPosting":
            desc = strip_html(str(data.get("description") or "")).strip()
            if desc:
                return desc
    return ""


def _read_detail(url: str) -> Read:
    if not url:
        return Read.text("")
    try:
        response = requests.get(url, headers=_DETAIL_HEADERS, timeout=REQUEST_TIMEOUT)
        if response.status_code != 200:
            return Read.failed(f"HTTP {response.status_code}")
        return Read.text(parse_thoughtworks_detail_html(response.text))
    except requests.RequestException as exc:
        return Read.failed(type(exc).__name__)


class ThoughtworksProvider:
    key = "thoughtworks"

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
            response = requests.get(endpoint, headers=_HEADERS, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            payload = response.json()
        except requests.Timeout as exc:
            _log.warning("    [Thoughtworks] listing timed out: %s", exc)
            return ProviderResult.error(ScrapeReason.TIMEOUT, str(exc))
        except Exception as exc:
            _log.warning("    [Thoughtworks] listing failed: %s", exc)
            return ProviderResult.error(ScrapeReason.API_BLOCKED, str(exc))

        jobs = parse_thoughtworks_listing_payload(payload, portal, max_jobs=max_jobs)
        if not jobs:
            return ProviderResult.success([])

        company = portal.get("company") or "Thoughtworks"
        reuse = DescriptionReuse.load(
            company,
            parser=DESCRIPTION_PARSER,
            platform="Thoughtworks",
            lookback=3,
            max_consecutive_failures=_MAX_REFUSED_READS,
        )
        postings = [
            Posting(job["job_id"], job["title"], job["location_city"], ref=job)
            for job in jobs
        ]
        found = reuse.describe_all(postings, read=lambda p: _read_detail(p.ref.get("job_url", "")))
        for job, desc in zip(jobs, found):
            if desc.text:
                job["raw_jd_text"] = desc.text
            job["description_source"] = desc.source
            job["description_parser"] = DESCRIPTION_PARSER
        reuse.log_summary(company)
        return ProviderResult.success(jobs)
