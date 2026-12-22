from __future__ import annotations

import logging
import re
from urllib.parse import quote

import requests

from config import REQUEST_TIMEOUT
from job_cap import job_limit
from providers._description_reuse import DescriptionReuse, Posting, Read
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
    "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
    "Content-Type": "application/json",
}

# The most the listing returns at once. Pages can hold 99 of 100 mid-list, so a
# short page is not the end.
_PAGE_SIZE = 100
# "descriprion" is PeopleStrong's own spelling; spelled correctly, the answer
# comes back without the description.
_DETAIL_PARTS = "basic,descriprion,skill,qualification"

# Bump when the text this provider extracts changes, so cached descriptions
# from an older parser are read again (providers/_description_reuse.py).
DESCRIPTION_PARSER = "peoplestrong/2"
_MAX_REFUSED_READS = 5

_YEARS_RE = re.compile(r"(\d+)\s*-\s*(\d+)\s*year", re.IGNORECASE)


def _base_url(portal: Portal) -> str:
    return (portal.get("endpoint") or "").strip().rstrip("/")


def _location(item: dict) -> str:
    """"India>Maharashtra>Mumbai>Matunga>Lodha Divino>Project Office" -> "Mumbai, Maharashtra, India".

    Levels below the city name offices and project sites. The country has to
    stay in the text: a job without one is left out of matching.
    """
    hierarchy = str(
        item.get("locationHierarchyComplete")
        or item.get("locationHierarchy")
        or item.get("joiningLocation")
        or ""
    ).strip()
    parts = [part.strip() for part in hierarchy.split(">") if part.strip()]
    return ", ".join(reversed(parts[:3])) if len(parts) > 1 else hierarchy


def _years(item: dict) -> tuple[int | None, int | None]:
    match = _YEARS_RE.search(str(item.get("expRange") or ""))
    return (int(match.group(1)), int(match.group(2))) if match else (None, None)


def _skill_text(item: dict) -> str:
    skills = item.get("skills") if isinstance(item.get("skills"), dict) else {}
    names = [*(skills.get("mustTohave") or []), *(skills.get("goodtohave") or [])]
    return "\n".join(str(name).strip() for name in names if name)


def parse_peoplestrong_listing_payload(payload: dict, portal: Portal) -> list[dict]:
    items = payload.get("response", []) if isinstance(payload, dict) else []
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        hierarchy = str(item.get("locationHierarchyComplete") or "")
        if portal.get("india_only", True) and not is_india(hierarchy):
            continue
        title = str(item.get("jobTitle") or item.get("designation") or "").strip()
        job_id = str(item.get("requisitionId") or item.get("jobCode") or "").strip()
        if not title or not job_id or job_id in seen:
            continue
        seen.add(job_id)
        min_years, max_years = _years(item)
        out.append({
            "job_id": job_id,
            "title": title,
            "job_url": str(item.get("jobDetailUrl") or "").strip(),
            "source_api_url": (
                f"{_base_url(portal)}/api/cp/rest/altone/cp/jobs/v1"
            ),
            "business_unit": item.get("organizationUnit"),
            "raw_jd_text": _skill_text(item),
            "location_city": _location(item),
            "date_posted": item.get("jobPostedDate"),
            "min_years_experience": min_years,
            "max_years_experience": max_years,
            "source_platform": "PeopleStrong",
            "industry": portal.get("industry", ""),
            "_job_code": item.get("jobCode"),
        })
    return out


def parse_peoplestrong_detail(payload: dict) -> str:
    """The job's description with its qualifications.

    The same answer names the recruiter; nothing about them is read.
    """
    detail = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(detail, dict):
        return ""
    body = strip_html(str(detail.get("jobDescription") or "")).strip()
    if not body:
        return ""
    wanted = [str(q).strip() for q in detail.get("qualifications") or [] if str(q).strip()]
    return f"{body}\n\nQualifications: {', '.join(wanted)}" if wanted else body


def _detail_api_url(portal: Portal, job: dict) -> str:
    job_code = str(job.get("_job_code") or job.get("job_id") or "").replace("/", "_")
    return (
        f"{_base_url(portal)}/api/cp/rest/altone/cp/job/"
        f"{quote(job_code)}/v2?part={_DETAIL_PARTS}&isReqId=false"
    )


def _read_detail(portal: Portal, job: dict) -> Read:
    try:
        response = requests.get(_detail_api_url(portal, job), headers=_HEADERS, timeout=REQUEST_TIMEOUT)
        if response.status_code != 200:
            return Read.failed(f"HTTP {response.status_code}")
        return Read.text(parse_peoplestrong_detail(response.json()))
    except (requests.RequestException, ValueError) as exc:
        return Read.failed(type(exc).__name__)


def _listing_page(portal: Portal, offset: int) -> Page:
    response = requests.post(
        f"{_base_url(portal)}/api/cp/rest/altone/cp/jobs/v1?offset={offset}&limit={_PAGE_SIZE}",
        headers=_HEADERS,
        json={},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()
    items = payload.get("response") if isinstance(payload, dict) else None
    total = payload.get("totalRecords") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError("the listing answered without jobs")
    return Page(items=items, total=total if isinstance(total, int) else None)


class PeopleStrongProvider:
    key = "peoplestrong"

    def scrape(
        self,
        portal: Portal,
        *,
        max_jobs: int | None = None,
        validate_mode: bool = False,
    ) -> ProviderResult:
        if not _base_url(portal).startswith("http"):
            return ProviderResult.error(ScrapeReason.CONFIG_ERROR, "bad_endpoint")
        limit = job_limit(max_jobs)
        jobs: list[dict] = []
        seen: set[str] = set()
        try:
            for items in paginate(lambda offset: _listing_page(portal, offset), step=_PAGE_SIZE):
                for job in parse_peoplestrong_listing_payload({"response": items}, portal):
                    if job["job_id"] not in seen:
                        seen.add(job["job_id"])
                        jobs.append(job)
                if len(jobs) >= limit:
                    break
        except (requests.RequestException, ValueError) as exc:
            _log.warning("    [PeopleStrong] listing failed for %s: %s", portal.get("company"), exc)
            if jobs:
                raise PartialSnapshot(jobs, f"listing stopped after {len(jobs)} jobs: {exc}") from exc
            reason = ScrapeReason.TIMEOUT if isinstance(exc, requests.Timeout) else ScrapeReason.API_BLOCKED
            return ProviderResult.error(reason, str(exc))
        jobs = jobs[:limit]

        reuse = DescriptionReuse.load(
            portal["company"],
            parser=DESCRIPTION_PARSER,
            platform="PeopleStrong",
            lookback=3,
            max_consecutive_failures=_MAX_REFUSED_READS,
        )
        postings = [Posting(job["job_id"], job["title"], job["location_city"], ref=job) for job in jobs]
        found = reuse.describe_all(postings, read=lambda posting: _read_detail(portal, posting.ref))
        for job, description in zip(jobs, found):
            # With no description, the listing's skill names are all there is.
            job["raw_jd_text"] = description.text or job["raw_jd_text"]
            job["description_source"] = description.source
            job["description_parser"] = DESCRIPTION_PARSER
            job.pop("_job_code", None)
        reuse.log_summary(portal["company"])
        return ProviderResult.success(jobs)
