from __future__ import annotations
from job_cap import job_limit

from schema import Portal

import json
import logging
import re
from urllib.parse import urlparse

import requests

from config import REQUEST_TIMEOUT
from providers._description_reuse import DescriptionReuse, Read
from providers._paginate import Page, paginate
from providers.base import ProviderResult, ScrapeReason
from utils import is_india, job_hash, strip_html

_log = logging.getLogger("mirror")

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Pages embed their data in phApp.ddo (JSON).
# We intentionally avoid a deep DOTALL brace regex here because some tenants
# embed very large JSON blobs and regex backtracking can become expensive.
_DDO_START = "phApp.ddo = "

_PAGE_SIZE = 500  # the most the search returns at once
_MAX_LISTING_PASSES = 3
_INDIA = {"country": ["India"]}

# Bump when the text this provider extracts changes, so cached descriptions
# from an older parser are read again (providers/_description_reuse.py).
DESCRIPTION_PARSER = "phenom_ssr/2"
# A site that refuses this many detail pages in a row is not asked again this run.
_MAX_REFUSED_READS = 5

# Job page embeds full JD in JobPosting JSON-LD.
_LDJSON_RE = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)


class PhenomSSRProvider:
    """Phenom SSR careers pages.

    - Listing: the facet search the site's own filter panel calls, up to 500
      jobs per request. The HTML results pages are not used: they hold 10 jobs
      each in an order that changes between requests (Godrej repeated enough
      rows to end at 84 of 736), and their "next" link drops the India filter.
    - Details: full JD in JobPosting JSON-LD, or (Godrej) only in
      phApp.ddo.jobDetail.data.job
    - `phenom_fields` narrows the listing when several employers share one
      board (DHL and Blue Dart; Oliver Wyman on Marsh's).
    """

    key = "phenom_ssr"

    def scrape(
        self,
        portal: Portal,
        *,
        max_jobs: int | None = None,
        validate_mode: bool = False,
    ) -> ProviderResult:
        if not _search_url(portal):
            return ProviderResult.error(ScrapeReason.CONFIG_ERROR, "missing_endpoint")
        try:
            return ProviderResult.success(_scrape_phenom_ssr(portal, max_jobs=max_jobs))
        except requests.Timeout as exc:
            return ProviderResult.error(ScrapeReason.TIMEOUT, str(exc))
        except (requests.RequestException, ValueError, AttributeError) as exc:
            # The whole listing is read before any job page, so a failure here
            # leaves nothing half-published.
            _log.error(f"    [ERROR] Phenom SSR {portal.get('company')}: {exc}")
            return ProviderResult.error(ScrapeReason.API_BLOCKED, str(exc))


def _search_url(portal: Portal) -> str:
    return (portal.get("endpoint") or "").strip() or (portal.get("careers_url") or "").strip()


def _extract_ddo(html: str) -> dict | None:
    """The page's embedded data object, or None when the page carries none."""
    start = html.find(_DDO_START)
    if start == -1:
        return None
    try:
        ddo, _ = json.JSONDecoder().raw_decode(html[start + len(_DDO_START):].lstrip())
    except ValueError:
        return None
    return ddo if isinstance(ddo, dict) else None


def _extract_jd_from_job_page(html: str) -> str:
    for m in _LDJSON_RE.finditer(html):
        raw = (m.group(1) or "").strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        for entry in obj if isinstance(obj, list) else [obj]:
            if isinstance(entry, dict) and entry.get("@type") == "JobPosting":
                text = strip_html(entry.get("description") or "")
                if text:
                    return text
    detail = ((_extract_ddo(html) or {}).get("jobDetail") or {}).get("data") or {}
    job = detail.get("job") if isinstance(detail, dict) else None
    return strip_html(job.get("description") or "") if isinstance(job, dict) else ""


def _slugify_title(title: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", (title or "").strip()).strip("-")
    return slug or "job"


def _locale_prefix_from_endpoint(endpoint: str) -> str:
    """
    Locale prefix of a search page: its path without the last segment.
    Example:
      /global/en/search-results      -> /global/en
      /global/en/oliver-wyman-search -> /global/en
    """
    parts = [part for part in (urlparse(endpoint).path or "").split("/") if part]
    return "/" + "/".join(parts[:-1]) if len(parts) > 1 else ""


def _job_detail_url_candidates(endpoint: str, *, job_seq_no: str, job_id: str, title: str) -> list[str]:
    """
    Generate likely Phenom SSR job detail URLs across tenants.

    Different tenants use different keys in the path:
      - /{locale}/job/{jobSeqNo}
      - /{locale}/job/{jobId}/{title-slug}
    """
    parsed = urlparse(endpoint)
    base = f"{parsed.scheme}://{parsed.netloc}"
    prefix = _locale_prefix_from_endpoint(endpoint)
    slug = _slugify_title(title)

    out: list[str] = []

    def _add(url: str) -> None:
        if url and url not in out:
            out.append(url)

    # ABB-like tenants (global/en) primarily resolve by jobId in the path.
    prefer_job_id = prefix.startswith("/global/")

    if prefer_job_id and job_id:
        _add(f"{base}{prefix}/job/{job_id}/{slug}")
        _add(f"{base}{prefix}/job/{job_id}")

    if job_seq_no:
        _add(f"{base}{prefix}/job/{job_seq_no}")
        _add(f"{base}{prefix}/job/{job_seq_no}/{slug}")
        # Legacy fallback seen on older tenants (e.g., some Adobe routes)
        _add(f"{base}/us/en/job/{job_seq_no}")

    if (not prefer_job_id) and job_id:
        _add(f"{base}{prefix}/job/{job_id}/{slug}")
        _add(f"{base}{prefix}/job/{job_id}")

    return out


def _read_job_page(candidates: list[str], *, referer: str) -> tuple[str, Read]:
    """(the URL that carries this job, its description read)."""
    best_url = best_jd = refused = ""
    for url in candidates:
        try:
            r = requests.get(url, headers={**_HEADERS, "Referer": referer}, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            refused = type(exc).__name__
            continue
        if r.status_code != 200:
            if r.status_code not in (404, 410):
                refused = f"HTTP {r.status_code}"
            continue
        jd = _extract_jd_from_job_page(r.text)
        # Prefer fuller descriptions when multiple URL patterns resolve.
        if len(jd) > len(best_jd):
            best_url, best_jd = url, jd
        # Good-enough full JD found; avoid extra fetch attempts.
        if len(best_jd) >= 1200:
            break
    if best_jd or not refused:
        return best_url, Read.text(best_jd)
    return "", Read.failed(refused)


def _search(search_url: str, fields: dict[str, list[str]], offset: int) -> Page:
    parsed = urlparse(search_url)
    country, _, lang = _locale_prefix_from_endpoint(search_url).strip("/").partition("/")
    country, lang = country or "global", lang or "en"
    r = requests.post(
        f"{parsed.scheme}://{parsed.netloc}/widgets",
        headers={**_HEADERS, "Accept": "application/json", "Referer": search_url},
        json={
            "ddoKey": "refineSearch",
            "lang": f"{lang}_{country}",
            "country": country,
            "deviceType": "desktop",
            "pageName": "search-results",
            "siteType": "external",
            "from": offset,
            "size": _PAGE_SIZE,
            # Without a fixed order, pages overlap and jobs go missing.
            "sort": {"order": "desc", "field": "postedDate"},
            "jobs": True,
            "counts": True,
            "all_fields": sorted(fields),
            "selected_fields": fields,
            "global": True,
            "keywords": "",
        },
        timeout=REQUEST_TIMEOUT,
    )
    r.raise_for_status()
    result = (r.json() or {}).get("refineSearch") or {}
    total = result.get("totalHits")
    jobs = (result.get("data") or {}).get("jobs") or []
    if not isinstance(total, int) or (offset < total and not jobs):
        raise ValueError("the search answered without job data")
    return Page(items=jobs, total=total)


def _seq_no(item: dict) -> str:
    return str(item.get("jobSeqNo") or item.get("jobId") or item.get("reqId") or "").strip()


def _list_jobs(search_url: str, fields: dict[str, list[str]]) -> list[dict]:
    """Every job the search reports, read again if pages overlapped."""
    found: dict[str, dict] = {}
    total = 0

    def fetch(offset: int) -> Page:
        nonlocal total
        page = _search(search_url, fields, offset)
        total = page.total or 0
        return page

    for _ in range(_MAX_LISTING_PASSES):
        for items in paginate(fetch, step=_PAGE_SIZE):
            for item in items:
                found.setdefault(_seq_no(item), item)
        if len(found) >= total:
            break
    return list(found.values())


def _scrape_phenom_ssr(portal: Portal, max_jobs: int | None = None) -> list[dict]:
    company = portal["company"]
    search_url = _search_url(portal)
    india_only = portal.get("india_only", True)
    cap = job_limit(max_jobs)
    reuse = DescriptionReuse.load(
        company,
        parser=DESCRIPTION_PARSER,
        platform="PhenomSSR",
        lookback=3,
        max_consecutive_failures=_MAX_REFUSED_READS,
    )

    fields = portal.get("phenom_fields") or (_INDIA if india_only else {})
    items = _list_jobs(search_url, fields)
    if portal.get("phenom_exclude_fields"):
        excluded = {_seq_no(item) for item in _list_jobs(search_url, portal["phenom_exclude_fields"])}
        items = [item for item in items if _seq_no(item) not in excluded]

    jobs: list[dict] = []
    seen_ids: set[str] = set()
    for item in items:
        job = _job_from_item(item, portal, search_url, india_only, seen_ids, reuse)
        if job is not None:
            jobs.append(job)
        if len(jobs) >= cap:
            break

    reuse.log_summary(company)
    _log.info(f"    {len(jobs)} India jobs fetched via Phenom SSR ({company})")
    return jobs


def _job_from_item(
    item: dict,
    portal: Portal,
    search_url: str,
    india_only: bool,
    seen_ids: set[str],
    reuse: DescriptionReuse,
) -> dict | None:
    title = (item.get("title") or "").strip()
    if not title:
        return None
    country = item.get("country") or item.get("standardisedCountry") or ""
    location = (
        item.get("location")
        or item.get("cityStateCountry")
        or item.get("cityState")
        or item.get("city")
        or ""
    )
    if india_only and not (is_india(country) or is_india(location)):
        # A job in several countries can lead with another one.
        location = next((p for p in item.get("multi_location") or [] if is_india(str(p))), "")
        if not location:
            return None

    job_seq_no = str(item.get("jobSeqNo") or "").strip()
    apply_url = item.get("applyUrl") or ""
    raw_job_id = str(item.get("jobId") or item.get("reqId") or "").strip()
    job_id = str(raw_job_id or job_seq_no or job_hash(title, apply_url))
    if not job_id or job_id in seen_ids:
        return None
    seen_ids.add(job_id)

    candidates = _job_detail_url_candidates(search_url, job_seq_no=job_seq_no, job_id=raw_job_id, title=title)
    page_url = ""

    def read() -> Read:
        nonlocal page_url
        page_url, outcome = _read_job_page(candidates, referer=search_url)
        return outcome

    place = location or "India"
    description = reuse.describe(
        job_id, title, place, read, floor=strip_html(item.get("descriptionTeaser") or "")
    )
    return {
        "job_id": job_id,
        "title": title,
        # Some boards (Godrej) give no apply link: the job's own page has the button.
        "job_url": apply_url or page_url or (candidates[0] if candidates else ""),
        "source_api_url": f"{urlparse(search_url).scheme}://{urlparse(search_url).netloc}/widgets",
        "business_unit": item.get("category") or "",
        "raw_jd_text": description.text,
        "description_source": description.source,
        "description_parser": DESCRIPTION_PARSER,
        "location_city": place,
        "locations": [location] if location else [],
        "date_posted": item.get("postedDate") or "",
        "source_platform": "PhenomSSR",
        "industry": portal.get("industry", ""),
    }
