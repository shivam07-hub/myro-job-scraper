from __future__ import annotations

"""Zwayam ATS provider (used by Rakuten India via openings.co).

Pattern: POST https://apic2.zwayam.com/jobs/search (multipart/form-data)
Fields: filterCri (JSON), domain, companyId (base64)
Response: data.data[] ES hits with _source containing job fields
Fields: jobTitle, location (str), id, shortDescription, jobUrl (slug)
Apply URL: https://{domain}/job/{jobUrl}
"""

import json
import logging
from base64 import b64decode
from urllib.parse import urlparse

import requests

from config import REQUEST_TIMEOUT
from providers._description_reuse import DescriptionReuse, Posting, Read
from providers._paginate import Page, paginate
from providers.base import ProviderResult, ScrapeReason
from schema import Portal
from utils import is_india, strip_html

_log = logging.getLogger("mirror")
_DEFAULT_API_URL = "https://apic2.zwayam.com/jobs/search"
_DETAIL_JD_MIN_CHARS = 1200
DESCRIPTION_PARSER = "zwayam/2"
_MAX_REFUSED_READS = 5

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
}


class ZwayamProvider:
    key = "zwayam"

    def scrape(
        self,
        portal: Portal,
        *,
        max_jobs: int | None = None,
        validate_mode: bool = False,
    ) -> ProviderResult:
        jobs = _scrape_zwayam(portal, max_jobs=max_jobs)
        if jobs is None:
            return ProviderResult.error(ScrapeReason.API_BLOCKED)
        return ProviderResult.success(jobs)


def _decode_company_id(company_id: str) -> str:
    try:
        return b64decode(company_id).decode("utf-8")
    except Exception:
        return company_id


def _detail_endpoint(api_url: str) -> str:
    parsed = urlparse(api_url)
    return f"{parsed.scheme}://{parsed.netloc}/jobs-service/v1/jobs/careersite"


def _inline_jd(src: dict) -> str:
    candidates = [
        strip_html(src.get(field) or "")
        for field in (
            "mediumDescription",
            "mediumDescriptionWithoutHtml",
            "shortDescription",
            "responsibility",
            "additionalDetails",
        )
    ]
    return max(candidates, key=len, default="")


def _read_detail_jd(
    *,
    api_url: str,
    headers: dict,
    company_id: str,
    job_url: str,
    job_id: str,
) -> Read:
    """Fetch Zwayam's public job-view payload when search returns a card teaser."""
    payload = {
        "jobUrl": job_url,
        "externalSource": "CAREERSITE",
        "campusUrl": "empty",
        "companyId": company_id,
        "jobId": job_id,
    }
    try:
        response = requests.post(
            _detail_endpoint(api_url),
            headers={**headers, "Content-Type": "application/json"},
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
    except Exception as exc:
        _log.debug("    [Zwayam] detail unavailable for %s: %s", job_id, exc)
        return Read.failed(type(exc).__name__)

    parts: list[str] = []
    for field in ("longDescription", "mediumDescriptionWithoutHtml", "shortDescription"):
        value = strip_html(data.get(field) or "") if isinstance(data, dict) else ""
        if value and value not in parts:
            parts.append(value)
    return Read.text("\n\n".join(parts))


def _scrape_zwayam(portal: Portal, max_jobs: int | None = None) -> list[dict] | None:
    careers_url = portal.get("careers_url", portal.get("endpoint", ""))
    parsed = urlparse(careers_url)
    domain = portal.get("zwayam_domain") or parsed.netloc
    company_id = portal.get("zwayam_company_id", "")
    decoded_company_id = _decode_company_id(company_id)
    india_only = portal.get("india_only", True)
    api_url = portal.get("zwayam_api_url") or _DEFAULT_API_URL

    if not company_id:
        _log.error(f"    [Zwayam] {portal['company']}: missing zwayam_company_id")
        return None

    headers = {
        **_HEADERS,
        "Origin": f"{parsed.scheme}://{domain}",
        "Referer": f"{parsed.scheme}://{domain}/",
    }

    jobs: list[dict] = []
    state = {"error_first": False}

    # paginationStartNo is a record OFFSET; Zwayam returns a small, variable page
    # and signals continuation via hasMoreData + totalCount. The shared paginator
    # owns the stop decision (advance by len, stop on total/has_more) — this is
    # what the old fixed `< 50` stop got wrong (Persistent 300->2 truncation).
    def fetch_page(offset: int) -> Page | None:
        filter_cri = {
            "paginationStartNo": offset,
            "selectedCall": "sort",
            "sortCriteria": {"name": "modifiedDate", "isAscending": False},
            "anyOfTheseWords": "",
        }
        files = {
            "filterCri": (None, json.dumps(filter_cri)),
            "domain":    (None, domain),
            "companyId": (None, company_id),
        }
        try:
            r = requests.post(api_url, headers=headers, files=files, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            inner = (r.json().get("data") or {})
        except Exception as e:
            _log.error(f"    [ERROR] Zwayam {portal['company']} start={offset}: {e}")
            if offset == 0:
                state["error_first"] = True
            return None
        return Page(items=inner.get("data") or [], total=inner.get("totalCount") or None,
                    has_more=inner.get("hasMoreData"))

    for hits in paginate(fetch_page, step=None):
        for hit in hits:
            src = hit.get("_source", hit)
            title = (src.get("jobTitle") or "").strip()
            if not title:
                continue

            loc = src.get("location") or src.get("city") or ""
            if india_only and not is_india(loc):
                continue

            jid = str(src.get("id") or "")
            slug = str(src.get("jobUrl") or jid)
            careers_path = parsed.path.rstrip("/")
            careers_base = f"{parsed.scheme}://{domain}{careers_path}"
            apply_url = f"{careers_base}/job/{slug}" if slug else careers_url
            if jid and slug:
                apply_url = f"{apply_url}?id={jid}"

            # Persistent's search board uses companyId=14977 while each job record
            # carries companyId=16344; the detail endpoint requires the job's own ID.
            detail_company_id = str(src.get("companyId") or decoded_company_id)

            jobs.append({
                "job_id":          jid,
                "title":           title,
                "job_url":         apply_url,
                "source_api_url":  api_url,
                "business_unit":   src.get("departmentName") or src.get("segment"),
                "raw_jd_text":     _inline_jd(src),
                "location_city":   loc,
                "date_posted":     src.get("modifiedDate") or src.get("createdDate"),
                "source_platform": "Zwayam",
                "industry":        portal.get("industry", ""),
                "_zwayam_slug":    slug,
                "_zwayam_cid":     detail_company_id,
            })

            if max_jobs and len(jobs) >= max_jobs:
                break
        if max_jobs and len(jobs) >= max_jobs:
            break

    if not jobs and state["error_first"]:
        return None  # couldn't reach the API at all -> API_BLOCKED

    need_detail = [
        job for job in jobs
        if len(job["raw_jd_text"]) < _DETAIL_JD_MIN_CHARS and job["job_id"] and job["_zwayam_slug"]
    ]
    if need_detail:
        reuse = DescriptionReuse.load(
            portal["company"],
            parser=DESCRIPTION_PARSER,
            platform="Zwayam",
            lookback=3,
            max_consecutive_failures=_MAX_REFUSED_READS,
        )
        postings = [
            Posting(job["job_id"], job["title"], job["location_city"], ref=job)
            for job in need_detail
        ]
        found = reuse.describe_all(
            postings,
            read=lambda p: _read_detail_jd(
                api_url=api_url,
                headers=headers,
                company_id=p.ref["_zwayam_cid"],
                job_url=p.ref["_zwayam_slug"],
                job_id=p.ref["job_id"],
            ),
        )
        for job, desc in zip(need_detail, found):
            if len(desc.text) > len(job["raw_jd_text"]):
                job["raw_jd_text"] = desc.text
            job["description_source"] = desc.source
            job["description_parser"] = DESCRIPTION_PARSER
        reuse.log_summary(portal["company"])

    for job in jobs:
        job.pop("_zwayam_slug", None)
        job.pop("_zwayam_cid", None)

    _log.info(f"    {len(jobs)} jobs via Zwayam ({portal['company']})")
    return jobs
