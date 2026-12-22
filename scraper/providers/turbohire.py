"""TurboHire career pages (Flipkart, Navi, Ola Electric).

The endpoint is the public careers page, `https://{tenant}.turbohire.co/careerpage/{orgId}`.
The page asks for an anonymous visitor token, then lists every open job in one
answer. `pageType=0` is the public page; `pageType=1` is the employer's internal
job board and must never be requested.
"""
from __future__ import annotations

import json
import logging
import re
from urllib.parse import quote, unquote, urlparse

import requests

from config import REQUEST_TIMEOUT
from job_cap import job_limit
from providers._description_reuse import DescriptionReuse, Read
from providers.base import PartialSnapshot, ProviderResult, ScrapeReason
from schema import Portal
from utils import is_india, strip_html

_log = logging.getLogger("mirror")

_API = "https://api.turbohire.co/api"
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"
)
_ORG_ID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)

# The listing cuts each description at 500 characters.
_LISTING_TEXT_LIMIT = 500
_FULL_TEXT_RE = re.compile(rb'"JobDescriptionV2":("(?:[^"\\]|\\.)*")')
_MAX_DETAIL_BYTES = 1_000_000

DESCRIPTION_PARSER = "turbohire/1"
_MAX_REFUSED_READS = 5


def _origin(portal: Portal) -> str:
    parsed = urlparse(portal.get("endpoint") or "")
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else ""


def _addresses(item: dict) -> list[str]:
    raw = item.get("Location")
    try:
        places = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return [raw.strip()] if raw.strip() else []
    if not isinstance(places, list):
        return []
    found = [str(place.get("Address") or "").strip() for place in places if isinstance(place, dict)]
    return [address for address in found if address]


def parse_turbohire_jobs(items: list[dict], portal: Portal) -> list[dict]:
    origin = _origin(portal)
    out: list[dict] = []
    for item in items:
        title = str(item.get("JobTitle") or "").strip()
        job_id = str(item.get("JobId") or "").strip()
        # Arrives percent-encoded for some jobs and not for others.
        public_id = unquote(str(item.get("JobIdObfuscated") or "").strip())
        if not title or not job_id or not public_id:
            continue
        places = _addresses(item)
        if portal.get("india_only", True):
            places = [place for place in places if is_india(place)]
            if not places:
                continue
        years = item.get("Experience") if isinstance(item.get("Experience"), dict) else {}
        out.append({
            "job_id": job_id,
            "title": title,
            "job_url": f"{origin}/job/publicjobs/{quote(public_id, safe='')}",
            "source_api_url": f"{_API}/careerpagev2/filteredjobs",
            "business_unit": item.get("Department") or "",
            "raw_jd_text": strip_html(item.get("JobDescV2") or ""),
            "location_city": places[0] if places else "",
            "locations": places,
            "date_posted": str(item.get("PublishedDate") or "")[:10],
            "min_years_experience": years.get("MinExp"),
            "max_years_experience": years.get("MaxExp"),
            "source_platform": "TurboHire",
            "industry": portal.get("industry", ""),
            "_public_id": public_id,
            "_is_cut": len(item.get("JobDescV2") or "") >= _LISTING_TEXT_LIMIT,
        })
    return out


def _session(origin: str) -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": _USER_AGENT,
        "Accept": "application/json",
        "Origin": origin,
        "Referer": f"{origin}/",
    })
    response = session.get(f"{_API}/token/noauth", timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    session.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
    return session


def _read_full_text(session: requests.Session, public_id: str) -> Read:
    """The full description, reading only as far as it.

    One job's answer is about 9.6 MB, nearly all of it form settings and the
    recruiter's details; the description sits in the first few kilobytes.
    """
    try:
        with session.get(
            f"{_API}/publicjobs",
            params={"jobId": public_id, "fieldVisibility": "None"},
            timeout=REQUEST_TIMEOUT,
            stream=True,
        ) as response:
            if response.status_code != 200:
                return Read.failed(f"HTTP {response.status_code}")
            body = b""
            for chunk in response.iter_content(16_384):
                body += chunk
                match = _FULL_TEXT_RE.search(body)
                if match:
                    return Read.text(strip_html(json.loads(match.group(1))))
                if len(body) > _MAX_DETAIL_BYTES:
                    break
        return Read.failed("no description in the answer")
    except (requests.RequestException, ValueError) as exc:
        return Read.failed(type(exc).__name__)


class TurboHireProvider:
    key = "turbohire"

    def scrape(
        self,
        portal: Portal,
        *,
        max_jobs: int | None = None,
        validate_mode: bool = False,
    ) -> ProviderResult:
        origin = _origin(portal)
        org_id = _ORG_ID_RE.search(portal.get("endpoint") or "")
        if not origin or not org_id:
            return ProviderResult.error(ScrapeReason.CONFIG_ERROR, "bad_endpoint")
        try:
            session = _session(origin)
            response = session.post(
                f"{_API}/careerpagev2/filteredjobs",
                params={"orgId": org_id.group(0), "pageType": 0},
                json={},
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            payload = response.json()
            items, total = payload["Result"] or [], int(payload["Total"])
        except requests.Timeout as exc:
            return ProviderResult.error(ScrapeReason.TIMEOUT, str(exc))
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            _log.warning("    [TurboHire] listing failed for %s: %s", portal.get("company"), exc)
            return ProviderResult.error(ScrapeReason.API_BLOCKED, str(exc))

        jobs = parse_turbohire_jobs(items, portal)
        if len(items) < total:
            raise PartialSnapshot(jobs, f"listing gave {len(items)} of {total} jobs")
        jobs = jobs[:job_limit(max_jobs)]

        reuse = DescriptionReuse.load(
            portal["company"],
            parser=DESCRIPTION_PARSER,
            platform="TurboHire",
            lookback=3,
            max_consecutive_failures=_MAX_REFUSED_READS,
        )
        for job in jobs:
            public_id, is_cut = job.pop("_public_id"), job.pop("_is_cut")
            listed = job["raw_jd_text"]
            description = reuse.describe(
                job["job_id"],
                job["title"],
                job["location_city"],
                lambda: _read_full_text(session, public_id) if is_cut else Read.text(listed),
                floor=listed,
            )
            job["raw_jd_text"] = description.text
            job["description_source"] = description.source
            job["description_parser"] = DESCRIPTION_PARSER
        reuse.log_summary(portal["company"])
        return ProviderResult.success(jobs)
