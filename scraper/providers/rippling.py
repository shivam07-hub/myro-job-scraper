"""Rippling ATS public board provider.

Uses Rippling's public ATS API on ``api.rippling.com`` (``ats.rippling.com``
started returning 403 to direct clients):
  - Listing: ``GET /platform/api/ats/v2/board/{slug}/jobs?page=N&pageSize=100``
  - Detail:  ``GET /platform/api/ats/v1/board/{slug}/jobs/{uuid}``
"""
from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

import requests

from config import REQUEST_TIMEOUT
from providers._description_reuse import DescriptionReuse, Posting, Read
from providers._paginate import Page, paginate
from providers.base import PartialSnapshot, ProviderResult, ScrapeReason, is_transport_failure
from schema import Portal
from utils import is_india, job_hash, strip_html

_log = logging.getLogger("mirror")

DESCRIPTION_PARSER = "rippling/2"
_API_BASE = "https://api.rippling.com/platform/api/ats"
_API_PAGE_SIZE = 100
_MAX_REFUSED_READS = 5

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
}

_BOARD_SLUG_RE = re.compile(r"/board/([^/]+)/jobs", re.IGNORECASE)
_SITE_SLUG_RE = re.compile(r"^/([^/]+)/jobs", re.IGNORECASE)


def _board_slug(endpoint: str) -> str:
    path = urlsplit((endpoint or "").strip()).path
    match = _BOARD_SLUG_RE.search(path) or _SITE_SLUG_RE.search(path)
    return match.group(1).strip() if match else ""


def _listing_url(slug: str) -> str:
    return f"{_API_BASE}/v2/board/{slug}/jobs"


def _detail_url(slug: str, job_id: str) -> str:
    return f"{_API_BASE}/v1/board/{slug}/jobs/{job_id}"


class RipplingProvider:
    key = "rippling"

    def scrape(
        self,
        portal: Portal,
        *,
        max_jobs: int | None = None,
        validate_mode: bool = False,
    ) -> ProviderResult:
        slug = str(portal.get("rippling_slug") or _board_slug(portal.get("endpoint", ""))).strip()
        if not slug:
            return ProviderResult.error(ScrapeReason.CONFIG_ERROR, "missing_rippling_slug")

        jobs = _fetch_api_jobs(portal, slug)
        if jobs is None:
            return ProviderResult.error(ScrapeReason.API_BLOCKED)
        if max_jobs:
            jobs = jobs[:max_jobs]
        if not jobs:
            return ProviderResult.success([])

        company = portal.get("company") or slug
        reuse = DescriptionReuse.load(
            company,
            parser=DESCRIPTION_PARSER,
            platform="Rippling",
            lookback=3,
            max_consecutive_failures=_MAX_REFUSED_READS,
        )
        postings = [
            Posting(job["job_id"], job["title"], job["location_city"], ref=job)
            for job in jobs
        ]
        found = reuse.describe_all(postings, read=lambda p: _read_detail(slug, p.ref, portal))
        for job, desc in zip(jobs, found):
            if desc.text:
                job["raw_jd_text"] = desc.text
            job["description_source"] = desc.source
            job["description_parser"] = DESCRIPTION_PARSER
        reuse.log_summary(company)
        return ProviderResult.success(jobs)


def _locations_text(locations) -> str:
    parts: list[str] = []
    for loc in locations or []:
        if isinstance(loc, str):
            parts.append(loc)
        elif isinstance(loc, dict):
            name = loc.get("name") or ", ".join(
                p for p in [loc.get("city"), loc.get("state"), loc.get("country")] if p
            )
            if name:
                parts.append(str(name))
    return " | ".join(dict.fromkeys(parts))


def _is_india_locations(locations) -> bool:
    for loc in locations or []:
        if isinstance(loc, dict) and (loc.get("countryCode") == "IN" or loc.get("country") == "India"):
            return True
    return is_india(_locations_text(locations))


def parse_rippling_listing_payload(
    payload: dict,
    portal: Portal,
    max_jobs: int | None = None,
) -> list[dict]:
    items = payload.get("items") if isinstance(payload, dict) else []
    return _items_to_jobs(items if isinstance(items, list) else [], portal, max_jobs)


def _fetch_api_jobs(portal: Portal, slug: str) -> list[dict] | None:
    """Page the public v2 board API. Returns None when page 0 fails."""
    url = _listing_url(slug)
    items: list[dict] = []
    state = {"error_first": False}

    def fetch_page(page_num: int) -> Page | None:
        try:
            r = requests.get(
                url,
                params={"page": page_num, "pageSize": _API_PAGE_SIZE},
                headers=_HEADERS,
                timeout=REQUEST_TIMEOUT,
            )
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            _log.error(f"    [ERROR] Rippling board API {portal['company']} page={page_num}: {e}")
            if page_num > 0 and is_transport_failure(e):
                raise PartialSnapshot(_items_to_jobs(items, portal), f"page {page_num} failed: {e}") from e
            if page_num == 0:
                state["error_first"] = True
            return None
        page_items = data.get("items") or []
        total_pages = int(data.get("totalPages") or 0)
        has_more = (page_num + 1) < total_pages if total_pages else None
        return Page(items=page_items, has_more=has_more)

    for page_items in paginate(fetch_page, start=0, step=1):
        items.extend(page_items)

    if not items and state["error_first"]:
        return None
    return _items_to_jobs(items, portal)


def _items_to_jobs(items: list, portal: Portal, max_jobs: int | None = None) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        locations = item.get("locations") or []
        if portal.get("india_only", True) and not _is_india_locations(locations):
            continue
        title = (item.get("name") or "").strip()
        if not title:
            continue
        url = item.get("url") or ""
        jid = str(item.get("id") or item.get("uuid") or job_hash(title, url))
        if jid in seen:
            continue
        seen.add(jid)
        dept = item.get("department") if isinstance(item.get("department"), dict) else {}
        out.append({
            "job_id": jid,
            "title": title,
            "job_url": url,
            "source_api_url": portal.get("endpoint", ""),
            "business_unit": dept.get("name"),
            "raw_jd_text": "",
            "location_city": _locations_text(locations),
            "date_posted": None,
            "source_platform": "Rippling",
            "industry": portal.get("industry", ""),
        })
        if max_jobs and len(out) >= max_jobs:
            break
    return out


def _description_text(description) -> str:
    if isinstance(description, str):
        return strip_html(description)
    if isinstance(description, dict):
        return "\n\n".join(
            part for part in (strip_html(str(v)) for v in description.values()) if part
        )
    return ""


def parse_rippling_detail_payload(payload: dict, fallback_url: str, portal: Portal) -> dict:
    if not isinstance(payload, dict) or not payload:
        return {}
    dept = payload.get("department") if isinstance(payload.get("department"), dict) else {}
    locations = payload.get("workLocations") or payload.get("locations") or []
    title = (payload.get("name") or "").strip()
    return {
        "job_id": str(payload.get("uuid") or payload.get("id") or job_hash(title, fallback_url)),
        "title": title,
        "job_url": payload.get("url") or fallback_url,
        "business_unit": dept.get("name"),
        "raw_jd_text": _description_text(payload.get("description")),
        "location_city": _locations_text(locations),
        "date_posted": payload.get("createdOn"),
        "source_platform": "Rippling",
        "industry": portal.get("industry", ""),
    }


def _read_detail(slug: str, job: dict, portal: Portal) -> Read:
    jid = str(job.get("job_id") or "").strip()
    if not jid:
        return Read.text("")
    try:
        r = requests.get(_detail_url(slug, jid), headers=_HEADERS, timeout=REQUEST_TIMEOUT)
        if r.status_code != 200:
            return Read.failed(f"HTTP {r.status_code}")
        detail = parse_rippling_detail_payload(r.json(), job.get("job_url", ""), portal)
    except (requests.RequestException, ValueError) as exc:
        return Read.failed(type(exc).__name__)
    if not detail:
        return Read.text("")
    for key in ("title", "job_url", "business_unit", "location_city", "date_posted"):
        if detail.get(key):
            job[key] = detail[key]
    return Read.text(detail.get("raw_jd_text") or "")
