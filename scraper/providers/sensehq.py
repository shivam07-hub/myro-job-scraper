"""SenseHQ career pages (Marico).

`https://{tenant}.sensehq.com/careers` is a Next.js page that carries its job
rows, descriptions included, in `__NEXT_DATA__`.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone

import requests

from config import REQUEST_TIMEOUT
from job_cap import job_limit
from providers._paginate import Page, paginate
from providers.base import PartialSnapshot, ProviderResult, ScrapeReason
from schema import Portal
from utils import is_india, strip_html

_log = logging.getLogger("mirror")

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html",
}
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)
_PAGE_SIZE = 50


def parse_sensehq_page(html: str) -> Page:
    match = _NEXT_DATA_RE.search(html)
    data = json.loads(match.group(1)) if match else {}
    listing = ((data.get("props") or {}).get("pageProps") or {}).get("jobsData")
    if not isinstance(listing, dict) or not isinstance(listing.get("rows"), list):
        raise ValueError("the page carries no job list")
    return Page(items=listing["rows"], total=listing.get("count"))


def _place(row: dict) -> str:
    """Rows name an office or a city, never a country; these boards are Indian employers'."""
    place = str(row.get("location") or "").strip()
    if not place:
        return "India"
    return place if is_india(place) and "india" in place.lower() else f"{place.title()}, India"


def _posted(row: dict) -> str:
    created = row.get("created_on")
    if not isinstance(created, (int, float)):
        return ""
    return datetime.fromtimestamp(created / 1000, tz=timezone.utc).date().isoformat()


def job_from_row(row: dict, portal: Portal) -> dict | None:
    title = str(row.get("title") or "").strip()
    job_id = str(row.get("id") or "").strip()
    if not title or not job_id:
        return None
    base = (portal.get("endpoint") or "").rstrip("/")
    # 0 to 0 years is a form left blank, not a job for freshers.
    max_years = row.get("experience_end") or None
    return {
        "job_id": job_id,
        "title": title,
        "job_url": f"{base}/jobs/{job_id}",
        "source_api_url": base,
        "business_unit": row.get("department") or "",
        "raw_jd_text": strip_html(row.get("description_external") or ""),
        "location_city": _place(row),
        "date_posted": _posted(row),
        "min_years_experience": row.get("experience_start") if max_years else None,
        "max_years_experience": max_years,
        "source_platform": "SenseHQ",
        "industry": portal.get("industry", ""),
    }


class SenseHQProvider:
    key = "sensehq"

    def scrape(
        self,
        portal: Portal,
        *,
        max_jobs: int | None = None,
        validate_mode: bool = False,
    ) -> ProviderResult:
        base = (portal.get("endpoint") or "").rstrip("/")
        if not base.startswith("http"):
            return ProviderResult.error(ScrapeReason.CONFIG_ERROR, "bad_endpoint")

        def fetch(page: int) -> Page:
            response = requests.get(
                base, params={"page": page, "pageSize": _PAGE_SIZE}, headers=_HEADERS, timeout=REQUEST_TIMEOUT
            )
            response.raise_for_status()
            return parse_sensehq_page(response.text)

        limit = job_limit(max_jobs)
        jobs: list[dict] = []
        try:
            for rows in paginate(fetch, step=1, id_of=lambda row: row.get("id")):
                jobs.extend(job for row in rows if (job := job_from_row(row, portal)))
                if len(jobs) >= limit:
                    break
        except (requests.RequestException, ValueError) as exc:
            _log.warning("    [SenseHQ] listing failed for %s: %s", portal.get("company"), exc)
            if jobs:
                raise PartialSnapshot(jobs, f"listing stopped after {len(jobs)} jobs: {exc}") from exc
            reason = ScrapeReason.TIMEOUT if isinstance(exc, requests.Timeout) else ScrapeReason.API_BLOCKED
            return ProviderResult.error(reason, str(exc))
        return ProviderResult.success(jobs[:limit])
