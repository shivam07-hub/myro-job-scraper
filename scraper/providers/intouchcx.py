from __future__ import annotations
from job_cap import job_limit

"""IntouchCX jobs from its Dayforce portal.

Listing API (what the portal page itself calls):
  POST https://jobs.dayforcehcm.com/api/geo/intouchcx/jobposting/search

25 jobs a page, worldwide, each with its full description and country code. The
WordPress feed on intouchcx.com used to list the same jobs; it has answered 500
since 2026-12-07, and the careers page now links only to this portal.
"""

import logging
import time
from urllib.parse import urlsplit

import requests

from config import REQUEST_TIMEOUT
from providers.base import ProviderResult, ScrapeReason
from schema import Portal
from utils import strip_html

_log = logging.getLogger("mirror")

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}
_PAUSE_SECONDS = 1.5


class IntouchCXProvider:
    key = "intouchcx"

    def scrape(
        self,
        portal: Portal,
        *,
        max_jobs: int | None = None,
        validate_mode: bool = False,
    ) -> ProviderResult:
        portal_url = (portal.get("endpoint") or "").strip()
        try:
            address = _search_address(portal_url)
        except ValueError as exc:
            return ProviderResult.error(ScrapeReason.CONFIG_ERROR, str(exc))

        cap = job_limit(max_jobs)
        jobs: list[dict] = []
        read = 0
        try:
            session = requests.Session()
            session.headers.update(_HEADERS)
            session.get(portal_url, timeout=REQUEST_TIMEOUT).raise_for_status()
            token = session.get(f"{address['origin']}/api/auth/csrf", timeout=REQUEST_TIMEOUT)
            token.raise_for_status()
            headers = {"X-CSRF-TOKEN": token.json()["csrfToken"]}
            while True:
                response = session.post(
                    address["search"], headers=headers, json={**address["body"], "paginationStart": read},
                    timeout=REQUEST_TIMEOUT,
                )
                response.raise_for_status()
                page = response.json()
                postings, total = page["jobPostings"], int(page["maxCount"])
                jobs.extend(parse_dayforce_postings(postings, portal))
                read += len(postings)
                if len(jobs) >= cap or read >= total:
                    break
                if not postings:
                    # Fewer jobs than the portal says it has: not the whole list.
                    return ProviderResult.partial(jobs, f"dayforce_stopped_at_{read}_of_{total}")
                time.sleep(_PAUSE_SECONDS)
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            _log.error(f"    [ERROR] Dayforce portal failed after {read} jobs: {exc}")
            if jobs:
                return ProviderResult.partial(jobs, f"dayforce_failed_at_{read}")
            return ProviderResult.error(ScrapeReason.API_BLOCKED, "dayforce_portal_failed")

        _log.info(f"    {len(jobs)} India jobs of {read} on the Dayforce portal")
        return ProviderResult.success(jobs[:cap])


def _search_address(portal_url: str) -> dict:
    """`https://jobs.dayforcehcm.com/<culture>/<client>/<board>` → its search."""
    parts = urlsplit(portal_url)
    segments = [segment for segment in parts.path.split("/") if segment]
    if not parts.netloc or len(segments) != 3:
        raise ValueError("bad_dayforce_portal_url")
    culture, client, board = segments
    origin = f"{parts.scheme}://{parts.netloc}"
    return {
        "origin": origin,
        "search": f"{origin}/api/geo/{client}/jobposting/search",
        "body": {
            "clientNamespace": client,
            "jobBoardCode": board,
            "cultureCode": culture,
            "distanceUnit": 0,
        },
    }


def parse_dayforce_postings(postings: list[dict], portal: Portal) -> list[dict]:
    """The India jobs on one page of the portal's search."""
    portal_url = (portal.get("endpoint") or "").rstrip("/")
    jobs: list[dict] = []
    for posting in postings:
        native_id, title = posting.get("jobPostingId"), str(posting.get("jobTitle") or "").strip()
        in_india = [
            str(place.get("formattedAddress") or place.get("cityName") or "India").strip()
            for place in posting.get("postingLocations") or []
            if place.get("isoCountryCode") == "IN"
        ]
        if not native_id or not title or not in_india:
            continue
        jobs.append(
            {
                "job_id": f"intouchcx-dayforce-{native_id}",
                "title": title,
                "job_url": f"{portal_url}/jobs/{native_id}",
                "source_api_url": portal_url,
                "business_unit": "",
                "raw_jd_text": strip_html(posting.get("jobDescription") or ""),
                "location_city": " | ".join(in_india),
                "date_posted": posting.get("postingStartTimestampUTC") or "",
                "source_platform": "IntouchCX",
                "industry": portal.get("industry", ""),
            }
        )
    return jobs
