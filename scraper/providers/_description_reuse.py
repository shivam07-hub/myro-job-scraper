"""DescriptionReuse — read each job description once.

A description almost never changes after posting (EY: 97.7% unchanged over
21 days), yet every run downloaded every one again, one request per posting.
Axis Bank posts "Business Development Associate" 2,932 times with one text;
Kotak posts ~10,000 listings carrying ~420 distinct descriptions.

The cache is the company's last complete run folder on local disk (never
Supabase). Before its per-posting detail request, a provider asks
`lookup()`; a miss means "fetch as before".

- A known posting with the same title and place, written by this parser
  version: reuse its description. A rolling refresh re-reads 1/14 of them a
  day, so every description is re-checked at least every two weeks.
- A known posting whose page had no description: keep that result and
  retry 1/7 of them a day instead of every run.
- A new posting whose title last run carried one description on at least
  5 postings and 95% of them, counting postings with no description against
  it: reuse that text, but only after a new posting of that title has been
  fetched this run and matched it. Any fetched mismatch, new or re-read,
  stops the title sharing for the rest of the run.

A failed detail request keeps the posting's cached text when there is one;
otherwise the row is marked `fetch_failed` and read again next run.

Only folders with a completion marker feed the cache. A missing or
unreadable cache means a full read, never a failed run.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from schema import MIN_JOB_DESCRIPTION_LEN, is_missing_jd_description
from utils import company_slug

_log = logging.getLogger("mirror")

COMPLETE_MARKER = "jobs.complete"  # writer.COMPLETE_MARKER_NAME

REFRESH_DAYS = 14
EMPTY_RETRY_DAYS = 7
SHARED_MIN_POSTINGS = 5
SHARED_MIN_SHARE = 0.95

FETCHED = "fetched"
CACHED = "cached"
SHARED = "shared"
# The detail request failed: the posting's empty description is not evidence
# that its page has none, so the next run reads it again.
FETCH_FAILED = "fetch_failed"


def normalize_text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _key(value) -> str:
    return normalize_text(value).lower()


def _due(job_id: str, period: int, today: date) -> bool:
    """Deterministic rolling slot: each posting comes due once per `period` days."""
    bucket = int(hashlib.sha1(job_id.encode("utf-8")).hexdigest()[:8], 16) % period
    return bucket == today.toordinal() % period


def latest_complete_folder(company: str, output_base: str | Path) -> Path | None:
    outputs = Path(output_base) / company_slug(company) / "Outputs"
    if not outputs.is_dir():
        return None
    for folder in sorted((p for p in outputs.iterdir() if p.is_dir()), reverse=True):
        if (folder / COMPLETE_MARKER).exists() and (folder / "jobs.json").exists():
            return folder
    return None


@dataclass(frozen=True)
class _Cached:
    title: str
    place: str
    description: str  # "" = the posting's page had no description


class DescriptionReuse:
    def __init__(
        self,
        cached: dict[str, _Cached],
        *,
        parser: str,
        today: date | None = None,
        source: str = "",
    ) -> None:
        self.parser = parser
        self.source = source
        self.today = today or date.today()
        self._cached = cached
        self._shared = _shared_titles(cached)
        self._verified: set[str] = set()
        self.counts: Counter[str] = Counter()

    @classmethod
    def off(cls, parser: str) -> "DescriptionReuse":
        return cls({}, parser=parser)

    @classmethod
    def load(
        cls,
        company: str,
        *,
        parser: str,
        platform: str,
        legacy_parser: str | None = None,
        output_base: str | Path | None = None,
        enabled: bool | None = None,
        today: date | None = None,
    ) -> "DescriptionReuse":
        """Cache from the newest complete folder.

        `platform` must match the rows' `source_platform`, so a company that
        moved ATS never reuses the old board's text. `legacy_parser` names the
        parser that wrote rows from before descriptions were stamped.
        """
        import config

        if enabled is None:
            enabled = config.DESCRIPTION_REUSE
        if not enabled:
            return cls.off(parser)
        folder = latest_complete_folder(company, output_base or config.OUTPUT_BASE)
        if folder is None:
            return cls.off(parser)
        try:
            rows = json.loads((folder / "jobs.json").read_text(encoding="utf-8"))
        except Exception as e:
            _log.warning(f"    description reuse: unreadable cache {folder} ({e}); reading every description")
            return cls.off(parser)
        if not isinstance(rows, list):
            _log.warning(f"    description reuse: unexpected cache shape in {folder}; reading every description")
            return cls.off(parser)

        cached: dict[str, _Cached] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            job_id = str(row.get("job_id") or "")
            if not job_id or row.get("source_platform") != platform:
                continue
            if (row.get("description_parser") or legacy_parser) != parser:
                continue
            if row.get("description_source") == FETCH_FAILED:
                continue
            description = str(row.get("job_description") or "")
            if is_missing_jd_description(description) or len(description.strip()) < MIN_JOB_DESCRIPTION_LEN:
                description = ""
            cached[job_id] = _Cached(_key(row.get("job_title")), _key(row.get("location_raw")), description)
        return cls(cached, parser=parser, today=today, source=str(folder))

    def lookup(self, job_id, title, place) -> tuple[str, str] | None:
        """(description, source) to use instead of fetching, or None to fetch."""
        job_id = str(job_id or "")
        title_key = _key(title)
        hit = self._cached.get(job_id) if job_id else None
        if hit is not None:
            if hit.title != title_key or hit.place != _key(place):
                return None  # the posting was edited: read it again
            period = REFRESH_DAYS if hit.description else EMPTY_RETRY_DAYS
            if _due(job_id, period, self.today):
                return None
            self.counts[CACHED] += 1
            return hit.description, CACHED
        if title_key in self._verified:
            self.counts[SHARED] += 1
            return self._shared[title_key], SHARED
        return None

    def known(self, job_id, title, place) -> str | None:
        """This posting's cached text, refresh slot or not: the fallback when a read fails."""
        hit = self._cached.get(str(job_id or ""))
        if hit is None or not hit.description:
            return None
        if hit.title != _key(title) or hit.place != _key(place):
            return None
        return hit.description

    def failed(self) -> None:
        self.counts[FETCH_FAILED] += 1

    def fetched(self, job_id, title, description) -> None:
        """Record a description read from the source this run."""
        self.counts[FETCHED] += 1
        text = normalize_text(description)
        hit = self._cached.get(str(job_id or ""))
        if hit is not None and hit.description and normalize_text(hit.description) != text:
            self.counts["changed"] += 1
        title_key = _key(title)
        shared = self._shared.get(title_key)
        if shared is None:
            return
        if normalize_text(shared) == text:
            # Only a new posting proves what new postings carry: a re-read
            # old posting can keep a template the company has since replaced.
            if hit is None:
                self._verified.add(title_key)
            return
        del self._shared[title_key]
        self._verified.discard(title_key)
        self.counts["shared_dropped"] += 1
        _log.info(f"    description reuse: '{normalize_text(title)}' no longer shares one description; reading each")

    def log_summary(self, company: str) -> None:
        if not self._cached:
            return
        c = self.counts
        _log.info(
            f"    {company}: descriptions {c[FETCHED]} fetched, {c[CACHED]} reused, "
            f"{c[SHARED]} shared, {c[FETCH_FAILED]} failed, {c['changed']} changed on re-read, "
            f"{c['shared_dropped']} titles stopped sharing (cache {Path(self.source).name})"
        )


def _shared_titles(cached: dict[str, _Cached]) -> dict[str, str]:
    by_title: dict[str, Counter[str]] = defaultdict(Counter)
    original: dict[str, str] = {}
    for posting in cached.values():
        text = normalize_text(posting.description)
        by_title[posting.title][text] += 1
        if text:
            original.setdefault(text, posting.description)
    shared: dict[str, str] = {}
    for title, counts in by_title.items():
        total = sum(counts.values())
        text, top = counts.most_common(1)[0]
        if text and total >= SHARED_MIN_POSTINGS and top / total >= SHARED_MIN_SHARE:
            shared[title] = original[text]
    return shared
