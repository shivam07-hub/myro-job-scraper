"""Kula career pages (MoEngage).

`https://careers.kula.ai/{tenant}` is a Next.js page that streams its whole job
list, descriptions included, in `self.__next_f` chunks. A description is held
once as a text row and the job points at it: `"job_description": "$1d"`.
"""
from __future__ import annotations

import json
import logging
import re

import requests

from config import REQUEST_TIMEOUT
from job_cap import job_limit
from providers.base import ProviderResult, ScrapeReason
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
_CHUNK_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_JOBS_RE = re.compile(r'"jobs":(?=\[)')
_TEXT_ROW_RE = re.compile(rb"([0-9a-f]+):T([0-9a-f]+),")


def _text_rows(stream: bytes) -> dict[str, str]:
    """`1d:T4a2,<0x4a2 bytes of text>` rows by id. Other rows end at a newline."""
    rows: dict[str, str] = {}
    at = 0
    while at < len(stream):
        match = _TEXT_ROW_RE.match(stream, at)
        if match:
            end = match.end() + int(match.group(2), 16)
            rows[match.group(1).decode()] = stream[match.end():end].decode("utf-8", "replace")
            at = end
        else:
            newline = stream.find(b"\n", at)
            at = len(stream) if newline < 0 else newline + 1
    return rows


def parse_kula_page(html: str) -> list[dict]:
    """The page's job rows with their descriptions filled in."""
    stream = "".join(json.loads(chunk) for chunk in _CHUNK_RE.findall(html))
    match = _JOBS_RE.search(stream)
    if not match:
        raise ValueError("the page carries no job list")
    items, _ = json.JSONDecoder().raw_decode(stream, match.end())
    texts = _text_rows(stream.encode("utf-8"))
    for item in items:
        detail = item.get("ats_job") or {}
        text = str(detail.get("job_description") or "")
        detail["job_description"] = texts.get(text[1:], "") if re.fullmatch(r"\$[0-9a-f]+", text) else text
    return items


def job_from_item(item: dict, portal: Portal, links: dict[str, str]) -> dict | None:
    title = str(item.get("title") or "").strip()
    job_id = str(item.get("id") or "").strip()
    if not title or not job_id:
        return None
    # The page also streams jobs it does not show: unlisted ones and ones for staff only.
    if item.get("kind") == "internal" or not item.get("listed") or not item.get("on_career_page"):
        return None
    detail = item.get("ats_job") or {}
    places = list(dict.fromkeys(
        str(office.get("location") or office.get("name") or "").strip()
        for office in detail.get("offices") or []
        if office.get("country_code") == "IN" or is_india(str(office.get("location") or ""))
    ))
    if portal.get("india_only", True) and not places:
        return None
    base = (portal.get("endpoint") or "").rstrip("/")
    return {
        "job_id": job_id,
        "title": title,
        "job_url": links.get(job_id) or f"{base}/{job_id}",
        "source_api_url": base,
        "business_unit": (detail.get("ats_department") or {}).get("name") or "",
        "raw_jd_text": strip_html(detail["job_description"]) if detail.get("job_description") else "",
        "location_city": " | ".join(places),
        "locations": places,
        "date_posted": str(item.get("launch_at") or "")[:10],
        "source_platform": "Kula",
        "industry": portal.get("industry", ""),
    }


class KulaProvider:
    key = "kula"

    def scrape(
        self,
        portal: Portal,
        *,
        max_jobs: int | None = None,
        validate_mode: bool = False,
    ) -> ProviderResult:
        base = (portal.get("endpoint") or "").rstrip("/")
        tenant = base.rsplit("/", 1)[-1]
        if not base.startswith("http") or not tenant:
            return ProviderResult.error(ScrapeReason.CONFIG_ERROR, "bad_endpoint")
        try:
            response = requests.get(base, headers=_HEADERS, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            items = parse_kula_page(response.text)
        except (requests.RequestException, ValueError) as exc:
            _log.warning("    [Kula] listing failed for %s: %s", portal.get("company"), exc)
            reason = ScrapeReason.TIMEOUT if isinstance(exc, requests.Timeout) else ScrapeReason.API_BLOCKED
            return ProviderResult.error(reason, str(exc))
        links = {
            job_id: f"{base}/{job_id}-{slug}"
            for job_id, slug in re.findall(rf'href="/{re.escape(tenant)}/(\d+)-([^"/?#]+)"', response.text)
        }
        jobs = [job for item in items if (job := job_from_item(item, portal, links))]
        return ProviderResult.success(jobs[:job_limit(max_jobs)])
