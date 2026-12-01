from __future__ import annotations

from schema import Portal

import logging
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from config import REQUEST_TIMEOUT
from providers._paginate import Page, paginate
from providers.base import PartialSnapshot, ProviderResult, ScrapeReason, is_transport_failure
from utils import is_india, job_hash, strip_html

_log = logging.getLogger("mirror")

_PAGE_LIMIT = 100  # the API maximum

_HEADERS = {
    "User-Agent":      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept":          "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Content-Type":    "application/json",
}


class SmartRecruitersProvider:
    key = "smartrecruiters"

    def scrape(
        self,
        portal: Portal,
        *,
        max_jobs: int | None = None,
        validate_mode: bool = False,
    ) -> ProviderResult:
        try:
            jobs = scrape_smartrecruiters(portal, max_jobs=max_jobs)
        except PartialSnapshot as partial:
            return ProviderResult.partial(partial.jobs, partial.note)
        if jobs is None:
            return ProviderResult.error(ScrapeReason.API_BLOCKED)
        return ProviderResult.success(jobs)


def _with_offset(url: str, offset: int) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.setdefault("limit", str(_PAGE_LIMIT))
    query["offset"] = str(offset)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _is_india_posting(location: dict) -> bool:
    """SmartRecruiters gives a structured ISO country code; trust it first.

    is_india() only knows a fixed list of cities and spellings, so a posting in
    Surat with country "in" failed it. The text check stays as the fallback for
    postings without a country code.
    """
    if (location.get("country") or "").strip().lower() == "in":
        return True
    text = " ".join(
        str(location.get(key) or "") for key in ("fullLocation", "city", "region", "country")
    )
    return is_india(text)


def _list_postings(portal: Portal, india_only: bool, max_jobs: int | None) -> tuple[list[dict], str | None]:
    """All postings across pages. Returns (postings, partial_note or None).

    Raises _FirstPageFailed when page one cannot be read.
    """
    list_url = portal["endpoint"]
    kept: list[dict] = []
    failure: str | None = None

    def fetch(offset: int) -> Page | None:
        nonlocal failure
        try:
            r = requests.get(_with_offset(list_url, offset), headers=_HEADERS, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            _log.error(f"    [ERROR] SmartRecruiters {portal['company']} offset={offset}: {e}")
            if offset == 0:
                raise _FirstPageFailed() from e
            if is_transport_failure(e):
                failure = f"offset {offset} failed: {e}"
            return None
        return Page(items=data.get("content") or [], total=data.get("totalFound"))

    for page in paginate(fetch, id_of=lambda posting: posting.get("id")):
        for posting in page:
            if india_only and not _is_india_posting(posting.get("location") or {}):
                continue
            kept.append(posting)
            if max_jobs and len(kept) >= max_jobs:
                return kept, None
    return kept, failure


class _FirstPageFailed(Exception):
    pass


def _to_job(posting: dict, portal: Portal, fetch_jd: bool) -> dict:
    loc = posting.get("location") or {}
    city = loc.get("city") or loc.get("country", "")
    ref = posting.get("ref", "")

    raw_jd = ""
    public_url = ref
    if ref and fetch_jd:
        try:
            jr = requests.get(ref, headers=_HEADERS, timeout=REQUEST_TIMEOUT)
            jr.raise_for_status()
            jdata = jr.json()
            sections = (jdata.get("jobAd") or {}).get("sections") or {}
            raw_jd = strip_html(
                sections.get("jobDescription", {}).get("text", "") or
                sections.get("qualifications", {}).get("text", "")
            )
            public_url = jdata.get("postingUrl") or jdata.get("applyUrl") or ref
        except Exception:
            pass

    return {
        "job_id":          str(posting.get("id") or job_hash(posting.get("name", ""), ref)),
        "title":           posting.get("name", ""),
        "job_url":         public_url,
        "source_api_url":  portal["endpoint"],
        "business_unit":   (posting.get("department") or {}).get("label"),
        "raw_jd_text":     raw_jd,
        "location_city":   city,
        "date_posted":     posting.get("releasedDate"),
        "source_platform": "SmartRecruiters",
        "industry":        portal.get("industry", ""),
    }


def scrape_smartrecruiters(portal: Portal, max_jobs: int | None = None) -> list[dict] | None:
    """SmartRecruiters: every listing page, then a per-posting JD fetch.

    A later listing page that fails on transport raises PartialSnapshot; its
    rows are evidence only (no JD fetch is spent on them).
    """
    india_only = portal.get("india_only", True)
    try:
        postings, failure = _list_postings(portal, india_only, max_jobs)
    except _FirstPageFailed:
        return None

    if failure:
        raise PartialSnapshot([_to_job(p, portal, fetch_jd=False) for p in postings], failure)

    _log.info(f"    {len(postings)} postings listed — fetching JDs...")
    return [_to_job(p, portal, fetch_jd=True) for p in postings]
