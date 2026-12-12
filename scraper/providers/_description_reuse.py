"""DescriptionReuse — decide each posting's description once, then read it once.

A description almost never changes after posting (EY: 97.7% unchanged over
21 days), yet every run downloaded every one again, one request per posting.
Axis Bank posts "Business Development Associate" 2,932 times with one text;
Kotak posts ~10,000 listings carrying ~420 distinct descriptions.

This module is the one place that answers "what is this posting's
description this run?". A provider supplies a `read` function for ONE
posting and gets back `Description(text, source)`; it never touches the cache,
the refresh schedule, the stop rules or the provenance labels itself:

    reuse = DescriptionReuse.load(company, parser=..., platform=...)
    d = reuse.describe(job_id, title, place, read=lambda: Read.text(...))   # one posting
    found = reuse.describe_all(postings, read=lambda p: Read.text(...))     # a whole listing

`read` answers with a `Read`: `Read.text(s)` (the page answered; `""` means it
has no description), `Read.failed(reason)` (the request did not work or was
refused, e.g. a bot challenge) or `Read.blocked(reason)` (the site will not
answer: stop).

The cache is the company's recent complete run folders on local disk (never
Supabase). A miss means "read as before".

- A known posting with the same title and place, written by this parser
  version: reuse its description. Every cached description is re-read once
  per REFRESH_DAYS. The slot is counted in days since the cache's run, so a
  weekly cron still reaches every posting (a day-of-period slot only ever
  hit two residues out of fourteen once runs were a week apart).
- A known posting whose page had no description: keep that result and retry
  once per EMPTY_RETRY_DAYS instead of every run.
- A new posting whose title last run carried one description on at least
  5 postings and 95% of them, counting postings with no description against
  it: reuse that text, but only after a new posting of that title has been
  fetched this run and matched. Any fetched mismatch, new or re-read,
  stops the title sharing for the rest of the run.

A read that did not work never erases what we knew. The posting keeps its
last known text from the newest cached run that has one (`CACHED`); with none
it is marked `fetch_failed` and read again next run. Reads stop for the rest
of the run when the site will not answer (`Read.blocked`) or, where the
provider asks for it, after several reads in a row failed or were refused
(`max_consecutive_failures`): the unread postings are carried the same way, so
a bot challenge costs a few requests, not one per posting.

`describe_all` reads in the order that serves roles best when reads may stop
early: one posting per role first (largest roles first), then the rest,
oldest first.

Only folders with a completion marker feed the cache. A missing or
unreadable cache means a full read, never a failed run.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, NamedTuple

from role_card import title_role_key
from schema import MIN_JOB_DESCRIPTION_LEN, is_missing_jd_description
from utils import company_slug

_log = logging.getLogger("mirror")

COMPLETE_MARKER = "jobs.complete"  # writer.COMPLETE_MARKER_NAME

REFRESH_DAYS = 28
EMPTY_RETRY_DAYS = 7
SHARED_MIN_POSTINGS = 5
SHARED_MIN_SHARE = 0.95

FETCHED = "fetched"
CACHED = "cached"
SHARED = "shared"
# The detail request failed or was never made: the posting's empty
# description is not evidence that its page has none, so the next run reads
# it again.
FETCH_FAILED = "fetch_failed"

_TEXT, _FAILED, _BLOCKED = "text", "failed", "blocked"


@dataclass(frozen=True)
class Read:
    """What one detail read found."""
    kind: str
    body: str = ""
    reason: str = ""

    @classmethod
    def text(cls, text: str = "") -> "Read":
        """The page answered. An empty text means the page has no description."""
        return cls(_TEXT, body=text or "")

    @classmethod
    def failed(cls, reason: str = "") -> "Read":
        """The request did not work (timeout, 5xx, unreadable answer, a bot
        challenge). `reason` says why when the site said so."""
        return cls(_FAILED, reason=reason)

    @classmethod
    def blocked(cls, reason: str = "blocked") -> "Read":
        """The site will not answer (a rate limit that outlasted our waits).
        Reading this company stops for the rest of the run."""
        return cls(_BLOCKED, reason=reason)


class Description(NamedTuple):
    text: str
    source: str  # FETCHED | CACHED | SHARED | FETCH_FAILED


@dataclass
class Posting:
    """One listed posting for `describe_all`."""
    job_id: str
    title: str
    place: str | None = None   # None: do not compare places (the listing's is not comparable)
    ref: Any = None            # the provider's own record, handed back to `read`
    age_days: int = 0          # older reads first among the non-heads
    must_read: bool = False    # never fill from a sibling's text (needs its own page)
    role_key: str = field(default="")

    def __post_init__(self) -> None:
        if not self.role_key:
            self.role_key = title_role_key(self.title, self.place or "")


def normalize_text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _key(value) -> str:
    return normalize_text(value).lower()


def _due(job_id: str, period: int, today: date, since: date | None = None) -> bool:
    """Deterministic rolling slot: each posting comes due once per `period` days.

    With `since` (the date of the cache's run) a posting is due when its slot
    fell on any day after `since` up to `today`, so runs a week apart still
    cover every posting once per `period`. Without it, the slot is the one
    residue of `today`, which assumes a run every day.
    """
    bucket = int(hashlib.sha1(job_id.encode("utf-8")).hexdigest()[:8], 16) % period
    if since is None:
        return bucket == today.toordinal() % period
    gap = (today - since).days
    if gap >= period:
        return True
    if gap <= 0:
        return False
    return (bucket - (since.toordinal() + 1)) % period < gap


def complete_folders(company: str, output_base: str | Path) -> list[Path]:
    """The company's complete run folders, newest first."""
    outputs = Path(output_base) / company_slug(company) / "Outputs"
    if not outputs.is_dir():
        return []
    return [
        folder for folder in sorted((p for p in outputs.iterdir() if p.is_dir()), reverse=True)
        if (folder / COMPLETE_MARKER).exists() and (folder / "jobs.json").exists()
    ]


def latest_complete_folder(company: str, output_base: str | Path) -> Path | None:
    folders = complete_folders(company, output_base)
    return folders[0] if folders else None


def _folder_date(folder: Path) -> date | None:
    try:
        return datetime.strptime(folder.name, "%Y_%m_%d").date()
    except ValueError:
        return None


@dataclass(frozen=True)
class _Cached:
    title: str
    place: str
    description: str  # "" = the posting's page had no description
    location: str = ""            # the place as the row published it
    locations: tuple[str, ...] = ()


# One clock for every company: Workday's limit is per client, not per tenant.
_last_read_at = 0.0


def _pace(seconds: float) -> None:
    global _last_read_at
    if seconds > 0:
        wait = _last_read_at + seconds - time.monotonic()
        if wait > 0:
            time.sleep(wait)
    _last_read_at = time.monotonic()


class DescriptionReuse:
    def __init__(
        self,
        cached: dict[str, _Cached],
        *,
        parser: str,
        today: date | None = None,
        source: str = "",
        since: date | None = None,
        pace_seconds: float = 0.0,
        max_consecutive_failures: int = 0,
    ) -> None:
        self.parser = parser
        self.source = source
        self.today = today or date.today()
        self.since = since
        self.pace_seconds = pace_seconds
        self.max_consecutive_failures = max_consecutive_failures
        self._cached = cached
        self._shared = _shared_titles(cached)
        self._verified: set[str] = set()
        self._failures_in_a_row = 0
        self._last_failure = ""
        self.stopped_reason = ""   # why reads stopped this run ("" = still reading)
        self.counts: Counter[str] = Counter()

    @property
    def blocked(self) -> bool:
        return bool(self.stopped_reason)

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
        legacy_empty_is_unknown: bool = False,
        lookback: int = 1,
        output_base: str | Path | None = None,
        enabled: bool | None = None,
        today: date | None = None,
        pace_seconds: float = 0.0,
        max_consecutive_failures: int = 0,
    ) -> "DescriptionReuse":
        """Cache from the newest complete folder(s).

        `platform` must match the rows' `source_platform`, so a company that
        moved ATS never reuses the old board's text. `legacy_parser` names the
        parser that wrote rows from before descriptions were stamped; with
        `legacy_empty_is_unknown` such a row with no text was a read that
        failed, not a page with none, so it is not cached at all.

        `lookback` newest complete folders are merged, newest posting entry
        winning, so a run that could not read a posting does not erase the
        text an earlier run had.
        """
        import config

        def make(cache=None, source="", since=None):
            return cls(
                cache or {}, parser=parser, today=today, source=source, since=since,
                pace_seconds=pace_seconds, max_consecutive_failures=max_consecutive_failures,
            )

        if enabled is None:
            enabled = config.DESCRIPTION_REUSE
        if not enabled:
            return make()
        folders = complete_folders(company, output_base or config.OUTPUT_BASE)[:max(1, lookback)]
        if not folders:
            return make()

        cached: dict[str, _Cached] = {}
        readable = 0
        for folder in reversed(folders):  # oldest first, so a newer entry replaces it
            try:
                rows = json.loads((folder / "jobs.json").read_text(encoding="utf-8"))
            except Exception as e:
                _log.warning(f"    description reuse: unreadable cache {folder} ({e}); skipping it")
                continue
            if not isinstance(rows, list):
                _log.warning(f"    description reuse: unexpected cache shape in {folder}; skipping it")
                continue
            readable += 1
            for row in rows:
                entry = _cache_entry(row, platform, parser, legacy_parser, legacy_empty_is_unknown)
                if entry is not None:
                    cached[entry[0]] = entry[1]
        if not readable:
            _log.warning("    description reuse: no readable cache; reading every description")
            return make()
        return make(cached, source=str(folders[0]), since=_folder_date(folders[0]))

    # ── the one interface providers use ──────────────────────────────────────

    def describe(
        self,
        job_id,
        title,
        place,
        read: Callable[[], Read],
        *,
        floor: str = "",
        allow_shared: bool = True,
    ) -> Description:
        """This posting's description: reuse it, or `read()` it once.

        `floor` is text the provider already has (a listing teaser): the
        result is never shorter than it.
        """
        hit = self.lookup(job_id, title, place, allow_shared=allow_shared)
        if hit is not None:
            text, source = hit
            if len(text) > len(floor):
                return Description(text, source)
            return Description(floor, FETCHED if floor else source)
        return self._resolve(job_id, title, place, self._attempt(read), floor)

    def describe_all(
        self,
        postings: list[Posting],
        read: Callable[[Posting], Read],
        *,
        budget: int | None = None,
    ) -> list[Description]:
        """Descriptions for a whole listing, in the order given.

        Postings nothing reusable covers are read one role at a time first,
        so that if reads stop early (a challenge, a budget) every role still
        has a described posting. `budget` caps the reads of a run but never
        below one per role.
        """
        results: dict[int, Description] = {}
        pending: list[int] = []
        for i, p in enumerate(postings):
            hit = self.lookup(p.job_id, p.title, p.place, allow_shared=not p.must_read)
            if hit is not None:
                results[i] = Description(*hit)
            else:
                pending.append(i)

        by_role: dict[str, list[int]] = defaultdict(list)
        for i in pending:
            by_role[postings[i].role_key].append(i)
        for members in by_role.values():
            members.sort(key=lambda i: -postings[i].age_days)  # oldest first
        heads = sorted(
            (members[0] for members in by_role.values()),
            key=lambda i: (-len(by_role[postings[i].role_key]), -postings[i].age_days),
        )
        head_set = set(heads)
        tails = sorted((i for i in pending if i not in head_set), key=lambda i: -postings[i].age_days)
        allowed = None if budget is None else max(budget, len(heads))

        start = self.counts["reads"]
        for i in heads + tails:
            p = postings[i]
            # A sibling fetched earlier this run may now vouch for this one.
            hit = self.lookup(p.job_id, p.title, p.place, allow_shared=not p.must_read)
            if hit is not None:
                results[i] = Description(*hit)
                continue
            if allowed is not None and self.counts["reads"] - start >= allowed:
                self.counts["deferred"] += 1
                results[i] = self._resolve(p.job_id, p.title, p.place, Read.failed(), "", count_failure=False)
                continue
            outcome = self._attempt(lambda p=p: read(p))
            results[i] = self._resolve(p.job_id, p.title, p.place, outcome, "")
        return [results[i] for i in range(len(postings))]

    # ── lower-level pieces (kept for providers that need them, and for tests) ─

    def lookup(self, job_id, title, place, *, allow_shared: bool = True) -> tuple[str, str] | None:
        """(description, source) to use instead of fetching, or None to fetch.

        `place=None` skips the place comparison, for a listing whose place text
        is not comparable with what a detail page gave last run.
        """
        job_id = str(job_id or "")
        title_key = _key(title)
        hit = self._cached.get(job_id) if job_id else None
        if hit is not None:
            if hit.title != title_key or (place is not None and hit.place != _key(place)):
                return None  # the posting was edited: read it again
            period = REFRESH_DAYS if hit.description else EMPTY_RETRY_DAYS
            if _due(job_id, period, self.today, self.since):
                return None
            self.counts[CACHED] += 1
            return hit.description, CACHED
        if allow_shared and title_key in self._verified:
            self.counts[SHARED] += 1
            return self._shared[title_key], SHARED
        return None

    def known(self, job_id, title, place) -> str | None:
        """This posting's cached text, refresh slot or not: the fallback when a read fails."""
        hit = self._cached.get(str(job_id or ""))
        if hit is None or not hit.description:
            return None
        if hit.title != _key(title) or (place is not None and hit.place != _key(place)):
            return None
        return hit.description

    def cached_entry(self, job_id) -> _Cached | None:
        """What the cache holds for a posting (its place as published, for providers
        whose detail page also supplies the location)."""
        return self._cached.get(str(job_id or ""))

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
        if not self._cached and not self.counts and not self.blocked:
            return
        c = self.counts
        cache = f" (cache {Path(self.source).name})" if self.source else ""
        stopped = f"; reads stopped ({self.stopped_reason})" if self.blocked else ""
        deferred = f", {c['deferred']} left for the next run" if c["deferred"] else ""
        carried = f" ({c['carried']} of them kept from earlier runs after a read did not work)" if c["carried"] else ""
        _log.info(
            f"    {company}: descriptions {c[FETCHED]} fetched in {c['reads']} reads, {c[CACHED]} reused, "
            f"{c[SHARED]} shared, {c[FETCH_FAILED]} not read{carried}{deferred}, {c['changed']} changed on re-read, "
            f"{c['shared_dropped']} titles stopped sharing{cache}{stopped}"
        )

    # ── internals ────────────────────────────────────────────────────────────

    def _attempt(self, read: Callable[[], Read]) -> Read:
        """One paced read, unless reads have already stopped for this company."""
        if self.blocked:
            return Read.blocked(self.stopped_reason)
        _pace(self.pace_seconds)
        self.counts["reads"] += 1
        outcome = read()
        if outcome.kind == _BLOCKED:
            self.stopped_reason = outcome.reason or "blocked"
            _log.warning(f"    description reads stopped for this run: {self.stopped_reason}")
        elif outcome.kind == _FAILED:
            self._failures_in_a_row += 1
            if outcome.reason:
                self._last_failure = outcome.reason
            if self.max_consecutive_failures and self._failures_in_a_row >= self.max_consecutive_failures:
                why = f": {self._last_failure}" if self._last_failure else ""
                self.stopped_reason = f"{self._failures_in_a_row} reads in a row refused or failed{why}"
                _log.warning(f"    description reads stopped for this run: {self.stopped_reason}")
        else:
            self._failures_in_a_row = 0
        return outcome

    def _resolve(self, job_id, title, place, outcome: Read, floor: str, *, count_failure: bool = True) -> Description:
        if outcome.kind == _TEXT:
            text = outcome.body if len(outcome.body) > len(floor) else floor
            self.fetched(job_id, title, text)
            return Description(text, FETCHED)
        # A read that did not work says nothing about the page: keep what we knew.
        if count_failure:
            self.failed()
        known = self.known(job_id, title, place)
        if known and len(known) > len(floor):
            self.counts["carried"] += 1
            return Description(known, CACHED)
        return Description(floor, FETCH_FAILED)


def _cache_entry(row, platform, parser, legacy_parser, legacy_empty_is_unknown) -> tuple[str, _Cached] | None:
    if not isinstance(row, dict):
        return None
    job_id = str(row.get("job_id") or "")
    if not job_id or row.get("source_platform") != platform:
        return None
    if (row.get("description_parser") or legacy_parser) != parser:
        return None
    if row.get("description_source") == FETCH_FAILED:
        return None
    description = str(row.get("job_description") or "")
    if is_missing_jd_description(description) or len(description.strip()) < MIN_JOB_DESCRIPTION_LEN:
        description = ""
        if legacy_empty_is_unknown and not row.get("description_source"):
            return None  # before descriptions were stamped, an empty one was a failed read
    locations = tuple(x for x in (row.get("locations") or ()) if isinstance(x, str) and x.strip())
    return job_id, _Cached(
        _key(row.get("job_title")), _key(row.get("location_raw")), description,
        location=str(row.get("location_raw") or ""), locations=locations,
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
