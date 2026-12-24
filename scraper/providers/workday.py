from __future__ import annotations

from schema import Portal

import json
import logging
import re
import threading
import time
import requests
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

import config
import firecrawl_client as fc
from config import REQUEST_TIMEOUT, WORKDAY_PAGE_SIZE, WORKDAY_MAX_JOBS, WORKDAY_JD_FETCH_LIMIT, WORKDAY_SLICE_MAX_PAGES
from providers import _workday_slices
from providers._description_reuse import CACHED, FETCHED, DescriptionReuse, Posting, Read
from providers.base import FALLBACK_FIRECRAWL_EXTRACT, PartialSnapshot, ProviderResult, ScrapeReason, is_transport_failure
from location_vocab import is_country_name, location_fields
from utils import is_india, job_hash, strip_html, workday_host, workday_req_id
from scrape_select import select_for_cap

_REGISTRY_PATH = Path(__file__).parent.parent / "workday_registry.json"
_registry_lock = threading.Lock()

_log = logging.getLogger("mirror")

_HEADERS = {
    "User-Agent":      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept":          "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Content-Type":    "application/json",
}

# Bump when Workday description parsing changes, so cached text from the old
# parser is read again instead of reused (providers/_description_reuse.py).
WORKDAY_DESCRIPTION_PARSER = "workday_cxs/1"
# Waits before the 2nd and 3rd try of a posting that answered a plain 429.
_RATE_LIMIT_WAITS = (5.0, 15.0)

_WORKDAY_BLOCKED = object()  # sentinel: API redirected/errored → try Firecrawl
_LOCALE_SEGMENT = re.compile(r"^[a-z]{2}(?:-[a-z]{2})?$", re.IGNORECASE)


def _workday_public_url(portal: Portal, external_path: str) -> str:
    """Return the addressable public URL for a Workday CXS posting.

    Workday's list API returns ``externalPath`` relative to the configured
    career site (usually ``/job/...``). The public router needs that site slug
    between the optional locale and the job path. Preserve a site already
    present so alternate CXS payload shapes cannot duplicate it.
    """
    external_path = (external_path or "").strip()
    tenant = (portal.get("tenant") or "").strip()
    instance = (portal.get("instance") or "").strip()
    career_site = (portal.get("career_site") or "").strip()
    if not external_path or not tenant or not instance or not career_site:
        return ""

    parsed = urlsplit(external_path)
    segments = [segment for segment in parsed.path.split("/") if segment]
    if not segments:
        return ""

    site_index = 1 if _LOCALE_SEGMENT.fullmatch(segments[0]) else 0
    if len(segments) <= site_index or segments[site_index].casefold() != career_site.casefold():
        segments.insert(site_index, career_site)

    path = "/" + "/".join(segments)
    if parsed.path.endswith("/"):
        path += "/"
    host = workday_host(tenant, instance)
    return urlunsplit(("https", host, path, parsed.query, parsed.fragment))


def _workday_url_city(external_path: str) -> str:
    """City from a posting path such as ``/job/Brussels/Title_R123``.

    Workday puts the primary location's slug right after ``/job/``. Only a
    plain place name is trusted. Office codes after the city are dropped
    ("Pune-PDC2C" -> "Pune"); slugs with ``---`` separators, a country, or
    more than three words ("India-Gujarat-Mehsana-384421") are too lossy to
    read back and return "".
    """
    segments = [s for s in urlsplit(external_path or "").path.split("/") if s]
    if "job" not in segments:
        return ""
    i = segments.index("job")
    if i + 2 >= len(segments):  # need the location slug and the title slug after it
        return ""
    slug = unquote(segments[i + 1])
    if "---" in slug:
        return ""
    words = []
    for word in slug.split("-"):
        if re.search(r"\d", word):
            break
        if word:
            words.append(word)
    if not words or len(words) > 3:
        return ""
    # "IndiaTamil-Nadu..." is "India, Tamil Nadu" with the comma slugged away.
    if any(re.search(r"[a-z][A-Z]", w) for w in words):
        return ""
    city = " ".join(words)
    lowered = city.lower()
    if is_country_name(city) or any(is_country_name(w) for w in words):
        return ""
    if any(w in lowered for w in ("location", "remote", "hybrid")):
        return ""
    return city


def _workday_location(location: str, external_path: str) -> str:
    """Keep a city-bearing location; a bare country or blank borrows the URL city."""
    location = (location or "").strip()
    if location and not is_country_name(location):
        return location
    city = _workday_url_city(external_path)
    if not city:
        return location
    return f"{city}, {location}" if location else city


class WorkdayProvider:
    key = "workday"

    def scrape(
        self,
        portal: Portal,
        *,
        max_jobs: int | None = None,
        validate_mode: bool = False,
        on_page_complete=None,
    ) -> ProviderResult:
        # Skip API entirely for Cloudflare-blocked tenants — go straight to Firecrawl
        if portal.get('workday_blocked'):
            _log.info(f"    [BLOCKED] {portal.get('company','')} — Cloudflare-blocked Workday, skip to Firecrawl")
            fallback_portal = dict(portal)
            if portal.get("careers_url"):
                fallback_portal["endpoint"] = portal["careers_url"]
            return ProviderResult.fallback(
                policy=FALLBACK_FIRECRAWL_EXTRACT,
                reason="workday_cloudflare_blocked",
                portal=fallback_portal,
            )

        also_listed: set[str] = set()
        jobs, reason = scrape_workday(portal, max_jobs=max_jobs, validate_mode=validate_mode,
                                      on_page_complete=on_page_complete, also_listed=also_listed)

        # Global mode returned 0 or blocked → retry with India UUID before giving up
        if not portal.get('india_only', True):
            should_retry = (
                (jobs is None and reason == ScrapeReason.API_BLOCKED) or
                (isinstance(jobs, list) and len(jobs) == 0 and reason == ScrapeReason.NO_JOBS)
            )
            if should_retry:
                _log.info(f"    [RETRY] Global 0/422 — retrying {portal.get('company','')} with India UUID")
                india_portal = {**portal, 'india_only': True}
                jobs2, reason2 = scrape_workday(india_portal, max_jobs=max_jobs, validate_mode=validate_mode,
                                                on_page_complete=on_page_complete)
                if jobs2 is not None and (len(jobs2) > 0 or jobs is None):
                    return ProviderResult(jobs=jobs2, reason=reason2)
                # India UUID also failed → fall through to Firecrawl
                if jobs is None or reason == ScrapeReason.API_BLOCKED:
                    fallback_portal = dict(portal)
                    if portal.get("careers_url"):
                        fallback_portal["endpoint"] = portal["careers_url"]
                    return ProviderResult.fallback(
                        policy=FALLBACK_FIRECRAWL_EXTRACT,
                        reason="workday_api_blocked",
                        portal=fallback_portal,
                    )

        if jobs is None:
            if reason == ScrapeReason.API_BLOCKED:
                fallback_portal = dict(portal)
                if portal.get("careers_url"):
                    fallback_portal["endpoint"] = portal["careers_url"]
                return ProviderResult.fallback(
                    policy=FALLBACK_FIRECRAWL_EXTRACT,
                    reason="workday_api_blocked",
                    portal=fallback_portal,
                )
            # CONFIG_ERROR: no India UUID found — skip, no Firecrawl fallback
            return ProviderResult.error(reason)
        return ProviderResult(jobs=jobs, reason=reason, also_listed=frozenset(also_listed))


def _listed_past_the_ceiling(company: str, endpoint: str, headers: dict, facets: dict) -> set[str]:
    """Which jobs the board still lists beyond the 2,000 it shows in one list."""
    if WORKDAY_SLICE_MAX_PAGES <= 0:
        return set()

    def ask(applied: dict, offset: int) -> dict:
        payload = {"appliedFacets": applied, "limit": WORKDAY_PAGE_SIZE, "offset": offset, "searchText": ""}
        for wait in _RATE_LIMIT_WAITS:
            try:
                return ask_once(payload)
            except (requests.RequestException, ValueError):
                time.sleep(wait)
        return ask_once(payload)

    def ask_once(payload: dict) -> dict:
        response = requests.post(endpoint, json=payload, headers=headers, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        return response.json()

    def read_id(posting: dict) -> str | None:
        path = posting.get('externalPath') or ''
        if not path or not str(posting.get('title') or '').strip():
            return None
        return posting.get('jobReqId') or workday_req_id(posting, path)

    _log.info(f"    [WORKDAY] {company}: reading the rest of the list in parts")
    read = _workday_slices.read_in_slices(
        ask, facets, read_id=read_id, page_size=WORKDAY_PAGE_SIZE, max_pages=WORKDAY_SLICE_MAX_PAGES,
    )
    _log.info(
        f"    [WORKDAY] {company}: {len(read.ids)} of {read.size} listed jobs seen in {read.pages} pages"
        + (f"; stopped early, {read.stopped}" if read.stopped else "")
    )
    return read.ids


def scrape_workday(
    portal: Portal,
    max_jobs: int | None = None,
    validate_mode: bool = False,
    on_page_complete=None,  # Callable[[list[dict], int], None] | None
    also_listed: set[str] | None = None,  # filled with every id on a list past the ceiling
) -> tuple[list[dict] | None, ScrapeReason]:
    """
    Returns (jobs, reason):
      ([...], SUCCESS/NO_JOBS)  — normal result
      (None,  API_BLOCKED)      — Cloudflare / HTTP redirect → try Firecrawl
      (None,  CONFIG_ERROR)     — no India UUID found for tenant → skip, no fallback

    Cap behavior (Phase B):
      - validate_mode or streaming (per-page JD via on_page_complete): the cap is an
        early pagination stop (cheap, order-agnostic) — unchanged legacy behavior.
      - standard capped run: page the FULL India listing (metadata only), then
        quality-select the top `max_jobs` on title/career_band, fetch JDs for exactly
        that set, and drop any that still have no JD. This is what stops a big Workday
        integrator (Accenture) from losing its technical tail to pagination order.
    """
    endpoint = portal['endpoint']
    india_only = portal.get('india_only', True)

    company = portal.get('company', '')
    if india_only and portal.get('workday_india_site'):
        # The whole career site is India-only, so it has no country facet to apply.
        _log.info(f"    [REGISTRY] India-only career site for {company}; no facet filter")
        india_only = False
    if india_only:
        use_search_text = bool(portal.get('workday_search_text'))
        if use_search_text:
            search_text_val = portal['workday_search_text']
            _log.info(f"    [REGISTRY] Using searchText='{search_text_val}' for {company}")
        elif portal.get('workday_facet_param'):
            facet_param = portal['workday_facet_param']
            india_uuids = portal.get('workday_india_uuids') or []
            _log.info(f"    [REGISTRY] Using hardcoded facet IDs for {company}")
        else:
            uuid_result = _workday_india_uuid(endpoint)
            if uuid_result is _WORKDAY_BLOCKED:
                return None, ScrapeReason.API_BLOCKED
            if uuid_result is None:
                _log.warning(f"    [WARN] no India UUID found for {company}")
                return None, ScrapeReason.CONFIG_ERROR
            facet_param, india_uuid = uuid_result
            india_uuids = [india_uuid]
            # Persist discovered UUID → next run skips discovery entirely
            _persist_uuid(company, facet_param, india_uuid)
    else:
        use_search_text = False
        search_text_val = ""
        facet_param = ""
        india_uuids = []
        _log.info(f"    [SCOPE] Global mode for {company} (no India facet filter)")

    parts = endpoint.split('/')
    referer = '/'.join(parts[:3]) + '/' + parts[-2] if len(parts) >= 8 else endpoint
    headers = {**_HEADERS, "Referer": referer}

    jobs, offset, page_num = [], 0, 0
    seen_ids: set[str] = set()
    truncated = False
    stubs = 0
    while True:
        if not india_only:
            facets = {}
        elif use_search_text:
            facets = {}
        else:
            facets = {facet_param: india_uuids}
            if portal.get('workday_it_uuids'):
                facets[portal['workday_it_facet_param']] = portal['workday_it_uuids']
        payload = {
            "appliedFacets": facets,
            "limit":  WORKDAY_PAGE_SIZE,
            "offset": offset,
            "searchText": search_text_val if use_search_text else "",
        }
        try:
            r = requests.post(endpoint, json=payload, headers=headers, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            _log.error(f"    [ERROR] Workday {portal['company']} offset={offset}: {e}")
            if offset == 0:
                return None, ScrapeReason.API_BLOCKED
            if is_transport_failure(e):
                raise PartialSnapshot(jobs, f"offset {offset} failed: {e}")
            break

        postings = data.get('jobPostings', [])
        new_on_page = 0
        for p in postings:
            ext = p.get('externalPath', '')
            # CXS list endpoint has no 'jobReqId'; derive the requisition id from
            # bulletFields[0] / the _R… path tail, hash only as last resort.
            jid = p.get('jobReqId') or workday_req_id(p, ext) or ''
            if jid and jid in seen_ids:
                continue
            if jid:
                seen_ids.add(jid)
            new_on_page += 1
            if not str(p.get('title') or '').strip() or not ext:
                # Workday lists a few entries that are only a requisition id: no
                # title, no page. 122 of them were live on Myro as blank jobs.
                stubs += 1
                continue

            url = _workday_public_url(portal, ext)
            loc = _workday_location(p.get('locationsText') or p.get('primaryLocation', ''), ext)
            if india_only and use_search_text and not is_india(loc):
                continue
            bf  = p.get('bulletFields') or []
            bu  = bf[1] if len(bf) > 1 else None
            job = {
                'job_id':          jid or job_hash(p.get('title', ''), url),
                'title':           p.get('title', ''),
                'job_url':         url,
                'source_api_url':  endpoint,
                'business_unit':   bu,
                'raw_jd_text':     strip_html(p.get('jobDescription', '')),
                **location_fields(loc),
                'date_posted':     p.get('postedOn'),
                'source_platform': 'Workday',
                'industry':        portal.get('industry', ''),
                '_ext':            ext,
            }
            jobs.append(job)

        # Listing pagination is metadata-only now; JDs are fetched after selection
        # (Phase B) so a big tenant does not fetch JDs for roles the cap will drop.
        page_num += 1

        # Past its ceiling (about 2,000 postings) Workday repeats a full page, and
        # `total` reads as if the list ended there. A real end is a short page.
        if new_on_page == 0 and len(postings) >= WORKDAY_PAGE_SIZE:
            _log.warning(f"    [WORKDAY] {company}: listing stopped at offset {offset} before its end")
            truncated = True
        if new_on_page == 0 or len(postings) < WORKDAY_PAGE_SIZE:
            break
        # Only validate mode early-stops at the cap. A real run pages the full India
        # listing so the quality selector can rank the whole pool before JD fetch.
        if max_jobs and validate_mode and len(jobs) >= max_jobs:
            _log.info(f"    [WORKDAY] Validate cap reached ({max_jobs} jobs) — stopping pagination")
            break
        if len(jobs) >= WORKDAY_MAX_JOBS:
            _log.info(f"    [WORKDAY] Listing ceiling reached ({WORKDAY_MAX_JOBS}) — stopping pagination")
            truncated = True
            break
        offset += WORKDAY_PAGE_SIZE

    if stubs:
        _log.info(f"    [WORKDAY] {company}: {stubs} entries with no title or page skipped")
    if truncated:
        for job in jobs:
            job['listing_truncated'] = True
        past_ceiling = offset >= _workday_slices.CEILING
        if also_listed is not None and past_ceiling and not (validate_mode or use_search_text):
            # Every job read above too: a cap below may drop some, and they are listed.
            also_listed |= {job['job_id'] for job in jobs}
            also_listed |= _listed_past_the_ceiling(company, endpoint, headers, facets)

    # ── Cap + JD fetch (Phase B) ──────────────────────────────────────────────
    # The loop above listed metadata only. Choose the roles to keep, then fetch JDs
    # for exactly that set, flushing in chunks (durability during the slow JD phase).
    # A quality-capped company (over the cap) ranks technical/JD-first and drops any
    # selected role that still has no JD — a role we cannot explain is not indexed.
    quality_cap = bool(max_jobs) and not validate_mode and len(jobs) > max_jobs
    if quality_cap:
        before = len(jobs)
        selected = select_for_cap(jobs, max_jobs)
        _log.info(f"    [WORKDAY] Quality cap: {before} listed → {len(selected)} selected (technical/JD-first)")
    elif max_jobs:
        selected = jobs[:max_jobs]
    else:
        selected = jobs

    # Descriptions are decided for the whole selected set at once, one role at a
    # time first (providers/_description_reuse.py), then flushed in pages.
    _fetch_workday_jds(selected, portal, limit=max_jobs or len(selected))
    kept: list[dict] = []
    for ci, i in enumerate(range(0, len(selected), WORKDAY_PAGE_SIZE)):
        chunk = selected[i:i + WORKDAY_PAGE_SIZE]
        if quality_cap:
            chunk = [j for j in chunk if (j.get('raw_jd_text') or '').strip()]
        kept.extend(chunk)
        if on_page_complete and chunk:
            on_page_complete(chunk, ci)
    jobs = kept
    if quality_cap:
        _log.info(f"    [WORKDAY] Quality cap: {len(jobs)} kept with JD")

    reason = ScrapeReason.SUCCESS if jobs else ScrapeReason.NO_JOBS
    return jobs, reason


def _persist_uuid(company: str, facet_param: str, india_uuid: str) -> None:
    """Write discovered India UUID back to workday_registry.json (thread-safe).
    Only writes if company has no existing registry entry — never overwrites manual entries.
    """
    with _registry_lock:
        try:
            registry = json.loads(_REGISTRY_PATH.read_text(encoding="utf-8")) if _REGISTRY_PATH.exists() else {}
            if company in registry:
                return  # manual entry takes precedence
            registry[company] = {"india_facet_param": facet_param, "india_uuid": india_uuid}
            _REGISTRY_PATH.write_text(json.dumps(registry, indent=2, ensure_ascii=False), encoding="utf-8")
            _log.info(f"    [REGISTRY] Persisted India UUID for {company} ({facet_param}={india_uuid[:8]}…)")
        except Exception as e:
            _log.warning(f"    [REGISTRY] Failed to persist UUID for {company}: {e}")


def _workday_india_uuid(endpoint: str):
    """POST with empty facets, recursively search response for 'India' UUID.
    Returns: (facet_param, uuid) | None (no India facet) | _WORKDAY_BLOCKED (redirect/error)
    """
    parts = endpoint.split('/')
    referer = '/'.join(parts[:3]) + '/' + parts[-2] if len(parts) >= 8 else endpoint
    headers = {**_HEADERS, "Referer": referer}
    try:
        r = requests.post(
            endpoint,
            json={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""},
            headers=headers,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=False,
        )
        if r.status_code in (301, 302, 303, 307, 308):
            _log.error(f"    [ERROR] Workday UUID discovery: redirect {r.status_code} — API blocked (Cloudflare)")
            return _WORKDAY_BLOCKED
        r.raise_for_status()
        body = r.text.strip()
        if not body:
            _log.error("    [ERROR] Workday UUID discovery: empty response body")
            return _WORKDAY_BLOCKED
        return _find_india_id(r.json())
    except Exception as e:
        _log.error(f"    [ERROR] Workday UUID discovery: {e}")
        return _WORKDAY_BLOCKED


def _find_india_id(obj, _parent_facet_param: str = 'locationCountry') -> tuple[str, str] | None:
    """Recursively walk Workday facet JSON to find (facet_parameter, India UUID)."""
    if isinstance(obj, list):
        for item in obj:
            result = _find_india_id(item, _parent_facet_param)
            if result:
                return result
    elif isinstance(obj, dict):
        facet_param = obj.get('facetParameter', _parent_facet_param)
        descriptor = (obj.get('descriptor') or obj.get('name') or '').lower()
        if descriptor == 'india':
            uid = obj.get('id') or obj.get('value')
            return (facet_param, uid) if uid else None
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                result = _find_india_id(v, facet_param)
                if result:
                    return result
    return None


def _fetch_workday_jds(jobs: list[dict], portal: Portal, limit: int | None = None) -> None:
    """
    Fill raw_jd_text for Workday jobs, reading each description once.

    A posting known from a recent complete run reuses its text (and its detail
    location, which only the detail page supplies); a new posting of a role
    that shares one text needs one read; the rest are read one role at a time
    first, politely: one request at a time, seconds apart. A bot challenge
    stops the company's reads at once, a plain 429 is waited out twice and
    then stops them, and what could not be read keeps its last known text or
    is marked `fetch_failed` so the next run tries again. See
    providers/_description_reuse.py.

    Mutates jobs in-place. Reads at most `limit` descriptions (default
    WORKDAY_JD_FETCH_LIMIT), though never fewer than one per distinct role.
    """
    tenant   = portal.get('tenant', '')
    instance = portal.get('instance', '')
    if not tenant or not instance:
        return

    for job in jobs:
        if job.get('raw_jd_text'):  # the listing itself carried the text
            job.setdefault('description_source', FETCHED)
            job.setdefault('description_parser', WORKDAY_DESCRIPTION_PARSER)
    to_fetch = [j for j in jobs if not j.get('raw_jd_text') and j.get('_ext')]
    if not to_fetch:
        return

    company = portal.get('company', '')
    career_site = portal.get('career_site', '')
    cxs_base = f"https://{workday_host(tenant, instance)}/wday/cxs/{tenant}/{career_site}"
    _log.info(f"    Reading JDs for {len(to_fetch)}/{len(jobs)} jobs via Workday CXS API...")

    reuse = DescriptionReuse.load(
        company,
        parser=WORKDAY_DESCRIPTION_PARSER,
        platform="Workday",
        legacy_parser=WORKDAY_DESCRIPTION_PARSER,  # unchanged since the 2026-09-15 import
        legacy_empty_is_unknown=True,              # before stamping, no text meant a failed read
        lookback=config.WORKDAY_CACHE_LOOKBACK,
        pace_seconds=config.WORKDAY_JD_READ_INTERVAL,
        max_consecutive_failures=config.WORKDAY_JD_MAX_FAILURES,
    )
    postings = [
        Posting(
            job_id=str(j.get('job_id') or ''),
            title=j.get('title') or '',
            place=None,  # the listing's place ("2 Locations") is not what a detail page gave last run
            ref=j,
            age_days=_posted_days_ago(j.get('date_posted')),
            # A bare country sits in location_country and is an answer, not a gap:
            # reading each of those pages every run is what trips the challenge.
            must_read=_needs_detail_location(j.get('location_city') or j.get('location_country')),
        )
        for j in to_fetch
    ]
    challenged: list[bool] = []

    def read(p: Posting) -> Read:
        outcome = _read_workday_detail(p.ref, cxs_base)
        if outcome.reason == "bot challenge":
            challenged.append(True)
        return outcome

    found = reuse.describe_all(postings, read, budget=limit or WORKDAY_JD_FETCH_LIMIT)

    for job, description in zip(to_fetch, found):
        job['raw_jd_text'] = description.text
        job['description_source'] = description.source
        job['description_parser'] = WORKDAY_DESCRIPTION_PARSER
        if description.source == CACHED:
            entry = reuse.cached_entry(job.get('job_id'))
            if entry is not None and entry.location:
                job.update(location_fields(entry.location))
                job['locations'] = list(entry.locations) or [entry.location]
    reuse.log_summary(company)

    # A challenge or rate limit is the site saying no: do not route around it.
    # Any other total failure may be the API alone, so try the job pages once.
    still_missing = [j for j in to_fetch if not j.get('raw_jd_text') and j.get('job_url')]
    if still_missing and not reuse.blocked and not challenged and reuse.counts[FETCHED] == 0:
        urls = [j['job_url'] for j in still_missing]
        _log.info(f"    [FC FALLBACK] Scraping {len(urls)} Workday JD pages via Docker...")
        BATCH = 20
        fc_ok = 0
        for i in range(0, len(urls), BATCH):
            batch_urls = urls[i:i + BATCH]
            results = fc.batch_scrape(batch_urls)
            for job in still_missing[i:i + BATCH]:
                md = results.get(job['job_url'], '')
                if md and len(md) > 500:
                    job['raw_jd_text'] = md
                    job['description_source'] = FETCHED
                    fc_ok += 1
        _log.info(f"    [FC FALLBACK] JDs via Firecrawl: {fc_ok} ok  {len(still_missing) - fc_ok} missing")


_MULTI_LOCATION = re.compile(r"^\s*\d+\s+locations?\s*$", re.IGNORECASE)
_POSTED_DAYS = re.compile(r"(\d+)\+?\s+days?\s+ago", re.IGNORECASE)


def _needs_detail_location(listing_location) -> bool:
    """Only the detail page names the cities of a multi-location posting."""
    text = str(listing_location or "").strip()
    return not text or bool(_MULTI_LOCATION.match(text))


def _posted_days_ago(posted_on) -> int:
    """"Posted 3 Days Ago" -> 3, "Posted 30+ Days Ago" -> 30, today/unknown -> 0."""
    text = str(posted_on or "")
    if "yesterday" in text.lower():
        return 1
    match = _POSTED_DAYS.search(text)
    return int(match.group(1)) if match else 0


def _is_challenge(response) -> bool:
    """Cloudflare is asking for a browser, not slowing us down."""
    headers = getattr(response, "headers", None) or {}
    if str(headers.get("Cf-Mitigated", "")).lower() == "challenge":
        return True
    status = getattr(response, "status_code", 200)
    return status in (403, 429, 503) and "text/html" in str(headers.get("Content-Type", "")).lower()


def _retry_after(response) -> float | None:
    try:
        seconds = float((getattr(response, "headers", None) or {}).get("Retry-After"))
    except (TypeError, ValueError):
        return None
    return min(max(seconds, 1.0), 60.0)


def _read_workday_detail(job: dict, cxs_base: str) -> Read:
    """One posting's detail JSON: its description, and the locations only it names.

    A bot challenge is a refused read, not a slow one: waiting cannot clear it, so
    it is not retried, and the company's reads stop after several in a row
    (WORKDAY_JD_MAX_FAILURES; some tenants challenge only some requests).
    A plain 429 is waited out (Retry-After, else 5 s then 15 s) and, if it
    outlasts the waits, stops the company's reads.
    """
    url = cxs_base + job['_ext']
    for attempt in range(len(_RATE_LIMIT_WAITS) + 1):
        try:
            r = requests.get(url, headers=_HEADERS, timeout=REQUEST_TIMEOUT)
        except Exception:
            return Read.failed()
        if _is_challenge(r):
            return Read.failed("bot challenge")
        status = getattr(r, "status_code", 200)
        if status == 429:
            if attempt == len(_RATE_LIMIT_WAITS):
                return Read.blocked("rate limited (429)")
            time.sleep(_retry_after(r) or _RATE_LIMIT_WAITS[attempt])
            continue
        if status in (404, 410):
            return Read.text("")  # the posting is gone; there is no page to read
        try:
            r.raise_for_status()
            info = r.json().get('jobPostingInfo', {})
        except Exception:
            return Read.failed()
        detail_location = _workday_location(_workday_detail_location(info), job['_ext'])
        if detail_location:
            job.update(location_fields(detail_location))
        detail_locations = _workday_detail_locations(info, detail_location)
        if detail_locations:
            job['locations'] = detail_locations
        jd = info.get('jobDescription', '') or info.get('jobSummary', '')
        return Read.text(strip_html(jd) if jd else "")
    return Read.failed()


def _workday_detail_location(info: dict) -> str:
    """Return the most concrete location string from a Workday detail payload."""
    location = info.get('location')
    if isinstance(location, str) and location.strip():
        return location.strip()
    if isinstance(location, dict):
        descriptor = location.get('descriptor')
        if isinstance(descriptor, str) and descriptor.strip():
            return descriptor.strip()

    req_location = info.get('jobRequisitionLocation')
    if isinstance(req_location, dict):
        descriptor = req_location.get('descriptor')
        if isinstance(descriptor, str) and descriptor.strip():
            return descriptor.strip()

    country = info.get('country')
    if isinstance(country, dict):
        descriptor = country.get('descriptor')
        if isinstance(descriptor, str) and descriptor.strip():
            return descriptor.strip()
    return ''


def _workday_detail_locations(info: dict, primary: str = '') -> list[str]:
    """All cities for a multi-location Workday posting (firecrawl #6).

    Workday CXS detail returns extra cities under additionalLocations (list of
    {descriptor}). Combine with the primary location, deduped and ordered.
    """
    out: list[str] = []
    if primary and primary.strip():
        out.append(primary.strip())
    additional = info.get('additionalLocations')
    if isinstance(additional, list):
        for entry in additional:
            descriptor = ''
            if isinstance(entry, str):
                descriptor = entry
            elif isinstance(entry, dict):
                descriptor = entry.get('descriptor') or ''
            descriptor = descriptor.strip() if isinstance(descriptor, str) else ''
            if descriptor and descriptor not in out:
                out.append(descriptor)
    return out
