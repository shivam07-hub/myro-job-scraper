"""Evidence-gated listing lifecycle policy for completed company source runs."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from typing import Any, Iterator

from company_skill_rollup import (
    add_dormant_skill_facts,
    build_company_skill_facts,
    write_company_skill_facts,
)
import listing_evidence
from job_postings import sync_company_postings
from postgrest_pages import read_all_rows
from writer import ALSO_LISTED_NAME


# Below half the last complete count, assume the scrape broke and demote
# nothing (decided 2026-10-03; 0.25 let a 1,300/2,523 EY half-list demote
# 1,129 open jobs).
MIN_SAFE_COVERAGE = 0.50
AGE_STALE_DAYS = 30
# Two weekly polls: which live jobs a run is measured against once the last
# complete run is older than AGE_STALE_DAYS.
RECENTLY_SEEN_DAYS = 14
_BATCH_SIZE = 200
_PAGE_SIZE = 1000
log = logging.getLogger("trusted_job_lifecycle")


@dataclass(frozen=True)
class SourceRunAssessment:
    status: str
    coverage_ratio: float | None
    failure_reason: str | None = None


def assess_source_run(
    *, current_count: int, prior_good_count: int | None
) -> SourceRunAssessment:
    if current_count <= 0:
        return SourceRunAssessment("failed", 0.0, "source returned zero jobs")
    if not prior_good_count:
        return SourceRunAssessment("complete", None)
    raw_coverage = current_count / prior_good_count
    # The database stores coverage as a bounded ratio.  A growing source can
    # legitimately return more jobs than the previous complete run; that is a
    # healthy expansion, not a value above the column's 1.0 upper bound.
    coverage = min(1.0, raw_coverage)
    if raw_coverage < MIN_SAFE_COVERAGE:
        return SourceRunAssessment(
            "partial",
            round(coverage, 6),
            f"coverage {raw_coverage:.1%} below {MIN_SAFE_COVERAGE:.0%} safety floor",
        )
    return SourceRunAssessment("complete", round(coverage, 6))


def stale_last_seen_cutoff(*, days: int = AGE_STALE_DAYS, today: datetime | None = None) -> int:
    """Integer YYYYMMDD: a job last seen before this was not seen in ``days``."""
    day = (today or datetime.now(timezone.utc)).date()
    return int((day - timedelta(days=days)).strftime("%Y%m%d"))


def sync_import_run(
    sb: Any,
    *,
    feed_run_id: str,
    json_files: list[Path],
    skill_id_map: dict[str, int],
    eligible_companies: set[str],
    quality_status: str,
    dry_run: bool,
    write_skill_facts: bool = True,
    eligible_job_ids: dict[str, dict[str, str]] | None = None,
    role_cards: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, int]:
    grouped = _load_company_jobs(
        json_files,
        eligible_companies,
        eligible_job_ids=eligible_job_ids,
    )
    read_times = _listed_at_by_company(json_files, eligible_companies)
    also_listed = _also_listed_by_company(json_files, eligible_companies)
    # A role-card company published cards, not the postings in its jobs.json.
    for company, cards in (role_cards or {}).items():
        if company in eligible_companies:
            grouped[company] = cards
    summary = {"complete": 0, "partial": 0, "failed": 0}
    for company, jobs in sorted(grouped.items()):
        result = sync_company_run(
            sb,
            feed_run_id=feed_run_id,
            company=company,
            jobs=jobs,
            skill_id_map=skill_id_map,
            quality_status=quality_status,
            dry_run=dry_run,
            write_skill_facts=write_skill_facts,
            read_at=read_times.get(company),
            also_listed=also_listed.get(company, frozenset()),
        )
        summary[result.status] += 1
    return summary


def sync_company_run(
    sb: Any,
    *,
    feed_run_id: str,
    company: str,
    jobs: list[dict[str, Any]],
    skill_id_map: dict[str, int],
    quality_status: str,
    dry_run: bool,
    write_skill_facts: bool = True,
    read_at: datetime | None = None,
    also_listed: frozenset[str] = frozenset(),
) -> SourceRunAssessment:
    current_ids = {str(job.get("job_id")) for job in jobs if job.get("job_id")}
    observed = observed_postings(jobs)
    if dry_run:
        return assess_source_run(current_count=observed, prior_good_count=None)

    company_id = _resolve_company(sb, company)
    _tag_company(sb, current_ids, company_id, company)
    existing = _fetch_company_jobs(sb, company_id)
    now = datetime.now(timezone.utc)
    prior_good = _prior_good_count(sb, company_id, existing, now)
    assessment = assess_source_run(
        current_count=observed, prior_good_count=prior_good
    )
    if quality_status != "ok" and assessment.status == "complete":
        assessment = SourceRunAssessment(
            "partial", assessment.coverage_ratio, "global import quality gate blocked"
        )
    # What the listing showed is open. What it did not reach proves nothing.
    if assessment.status == "complete" and any(job.get("listing_truncated") for job in jobs):
        assessment = SourceRunAssessment(
            "partial", assessment.coverage_ratio, "source listing stopped before its end"
        )
    source_key = _source_key(jobs)
    source_run_id = _write_source_run(
        sb,
        feed_run_id=feed_run_id,
        company=company,
        company_id=company_id,
        source_key=source_key,
        current_count=observed,
        prior_good_count=prior_good,
        assessment=assessment,
        jobs=jobs,
        now=now,
    )
    if assessment.status == "complete" and write_skill_facts:
        facts = build_company_skill_facts(
            jobs,
            skill_id_map=skill_id_map,
            source_run_id=source_run_id,
            company_id=company_id,
        )
        facts = add_dormant_skill_facts(
            facts,
            known_skill_ids=_known_company_skill_ids(sb, company_id),
            source_run_id=source_run_id,
            company_id=company_id,
        )
        write_company_skill_facts(
            sb, facts, source_run_id=source_run_id, batch_size=_BATCH_SIZE
        )
    observed_at = read_at or now
    # Seen on the list, past what the run read. That confirms a job Myro shows or
    # has hidden. It does not add a job, or bring back a closed one.
    confirmed = {
        str(row["job_id"]) for row in existing
        if row.get("job_id") in also_listed and row.get("listing_confidence") in ("active", "uncertain")
    }
    listed_ids = current_ids | confirmed
    listing_evidence.send(
        sb, "listed", listed_ids, observed_at=observed_at, source_run_id=source_run_id
    )
    if assessment.status == "complete":
        listing_evidence.send(
            sb,
            "missing",
            (
                row["job_id"] for row in existing
                if row.get("job_id") not in listed_ids
                and not (row.get("listing_confidence") == "closed" and row.get("is_active") is False)
            ),
            observed_at=observed_at,
            source_run_id=source_run_id,
        )
    cards = [job for job in jobs if "_postings" in job]
    if cards:
        sync_company_postings(
            sb,
            company=company,
            cards=cards,
            source_run_id=source_run_id,
            complete=assessment.status == "complete",
            now=now,
        )
    log.info(
        "Lifecycle %s: %s (%s current, %s observed, %s prior good, %s more still listed)",
        company, assessment.status, len(current_ids), observed, prior_good or 0,
        len(confirmed - current_ids),
    )
    return assessment


def observed_postings(jobs: list[dict[str, Any]]) -> int:
    """Openings this run saw: a role card counts its postings, a listing counts one.

    Coverage compares this with the last complete run, so a company that
    switches to role cards (10,729 postings -> 615 cards) is not mistaken for
    a broken scrape, and its old per-posting rows close on the first complete
    card run.
    """
    by_id = {str(job.get("job_id")): job for job in jobs if job.get("job_id")}
    return sum(max(1, int(job.get("open_postings") or 1)) for job in by_id.values())


def _load_company_jobs(
    json_files: list[Path],
    eligible_companies: set[str],
    *,
    eligible_job_ids: dict[str, dict[str, str]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for path in json_files:
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(rows, list):
            continue
        fallback = path.parent.parent.parent.name
        company = str((rows[0].get("company_name") if rows else fallback) or fallback)
        if company not in eligible_companies:
            continue
        allowed = eligible_job_ids.get(company) if eligible_job_ids is not None else None
        grouped.setdefault(company, []).extend(_published_rows(rows, allowed))
    return grouped


def _company_in(path: Path) -> str | None:
    """The company a jobs.json belongs to, as its rows name it."""
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(rows, list):
        return None
    fallback = path.parent.parent.parent.name
    return str((rows[0].get("company_name") if rows else fallback) or fallback)


def listed_at(json_path: Path) -> datetime | None:
    """When this company's list was read: the moment its scrape was marked complete.

    jobs.json itself is rewritten later by the matching-facts step, so its own
    time is not it. None for an old folder with no marker.
    """
    marker = json_path.with_name("jobs.complete")
    if not marker.exists():
        return None
    return datetime.fromtimestamp(marker.stat().st_mtime, tz=timezone.utc)


def _listed_at_by_company(
    json_files: list[Path], eligible_companies: set[str]
) -> dict[str, datetime]:
    found: dict[str, datetime] = {}
    for path in json_files:
        read_at = listed_at(path)
        company = _company_in(path) if read_at else None
        if read_at and company in eligible_companies:
            found[company] = min(read_at, found.get(company, read_at))
    return found


def _also_listed_by_company(
    json_files: list[Path], eligible_companies: set[str]
) -> dict[str, frozenset[str]]:
    found: dict[str, frozenset[str]] = {}
    for path in json_files:
        listed = path.with_name(ALSO_LISTED_NAME)
        company = _company_in(path) if listed.exists() else None
        if company in eligible_companies:
            ids = json.loads(listed.read_text(encoding="utf-8"))
            found[company] = found.get(company, frozenset()) | frozenset(ids)
    return found


def record_failed_run(
    sb: Any,
    *,
    feed_run_id: str,
    company: str,
    provider: str,
    reason: str,
    blocked: bool = False,
    run_marker: int | None = None,
) -> None:
    """A company that was tried and published nothing. Without this row it is
    indistinguishable from one that was never tried."""
    now = datetime.now(timezone.utc).isoformat()
    provider = (provider or "unknown").strip().lower() or "unknown"
    sb.table("job_source_runs").upsert(
        {
            "feed_run_id": feed_run_id,
            "company_name": company,
            "source_key": provider,
            "provider": provider,
            "started_at": now,
            "completed_at": now,
            "status": "blocked" if blocked else "failed",
            "observed_count": 0,
            "run_marker": run_marker,
            "failure_reason": reason[:500],
            "metadata": {"pipeline": "csv_importer"},
        },
        on_conflict="feed_run_id,company_name,source_key",
    ).execute()


def _published_rows(
    rows: list[Any], published: dict[str, str] | None
) -> Iterator[dict[str, Any]]:
    """Rows under the ids the importer published.

    jobs.json keeps the source id, and the importer renames a cross-company
    collision only in memory. ``published`` maps one to the other; a row it
    omits was withheld. Comparing the file's id directly drops every renamed
    row, which is why they never got a company_id or closed.
    """
    for row in rows:
        if not isinstance(row, dict):
            continue
        if published is None:
            yield row
        elif job_id := published.get(str(row.get("job_id") or "")):
            yield {**row, "job_id": job_id}


def _resolve_company(sb: Any, company: str) -> str:
    data = sb.rpc("resolve_company_entity", {"p_company_name": company}).execute().data
    if isinstance(data, list):
        data = data[0] if data else None
    if isinstance(data, dict):
        data = data.get("resolve_company_entity") or data.get("id")
    if not data:
        raise RuntimeError(f"Could not resolve company entity for {company}")
    return str(data)


def _tag_company(sb: Any, job_ids: set[str], company_id: str, company: str) -> None:
    """Give untagged jobs their company. One without it is never compared, so it
    could never be found missing.

    The jobs on today's list are tagged by id. One that left the list before it
    was ever tagged is found by the company's name: on 2026-12-24 that was all
    187 live jobs a complete list had stopped showing.
    """
    ids = sorted(job_ids)
    for start in range(0, len(ids), _BATCH_SIZE):
        sb.table("jobs").update({"company_id": company_id}).in_(
            "job_id", ids[start:start + _BATCH_SIZE]
        ).is_("company_id", "null").execute()
    sb.table("jobs").update({"company_id": company_id}).eq(
        "company_name", company
    ).eq("ingestion_source", "scraper").is_("company_id", "null").execute()


def _fetch_company_jobs(sb: Any, company_id: str) -> list[dict[str, Any]]:
    # Keyset pages ride idx_jobs_company_id_job_id
    # (sql/add_jobs_company_id_job_id_index.sql).
    return read_all_rows(
        lambda: sb.table("jobs").select(
            "job_id,is_active,last_seen,listing_confidence"
        ).eq("company_id", company_id),
        order_column="job_id",
        page_size=_PAGE_SIZE,
    )


def _prior_good_count(
    sb: Any, company_id: str, existing: list[dict[str, Any]], now: datetime
) -> int | None:
    """How many openings this run has to be measured against.

    The last complete run's count, while it is recent. Past the 30-day age rule
    that count protects nothing: every job it saw and nobody saw again is already
    closed. Keeping it left companies that shrank for good partial on every run
    (ANZ Bank: 482 in July, 17 since), so their closed jobs stayed up for 30 days.
    From then on the measure is the live jobs seen in the last two weeks. A run
    that a site cut short still falls well below those.
    """
    rows = sb.table("job_source_runs").select("observed_count,completed_at").eq(
        "company_id", company_id
    ).eq("status", "complete").order("completed_at", desc=True).limit(1).execute().data or []
    if not rows:
        return None
    completed_at = datetime.fromisoformat(str(rows[0]["completed_at"]).replace("Z", "+00:00"))
    if now - completed_at <= timedelta(days=AGE_STALE_DAYS):
        return int(rows[0]["observed_count"])
    cutoff = stale_last_seen_cutoff(days=RECENTLY_SEEN_DAYS, today=now)
    return sum(
        1 for row in existing
        if row.get("is_active") and int(row.get("last_seen") or 0) >= cutoff
    ) or None


def _known_company_skill_ids(sb: Any, company_id: str) -> set[int]:
    # A full import refreshes company skill demand from these rows. Siemens
    # has 2,870; one unpaged reply holds 1,000, so the rest never go dormant.
    rows = read_all_rows(
        lambda: sb.table("company_skill_profiles").select("skill_id").eq(
            "company_id", company_id
        ),
        order_column="skill_id",
        page_size=_PAGE_SIZE,
    )
    return {int(row["skill_id"]) for row in rows if row.get("skill_id") is not None}


def _write_source_run(
    sb: Any,
    *,
    feed_run_id: str,
    company: str,
    company_id: str,
    source_key: str,
    current_count: int,
    prior_good_count: int | None,
    assessment: SourceRunAssessment,
    jobs: list[dict[str, Any]],
    now: datetime,
) -> str:
    marker = max((int(job.get("batch_date") or 0) for job in jobs), default=0) or None
    payload = {
        "feed_run_id": feed_run_id,
        "company_name": company,
        "company_id": company_id,
        "source_key": source_key,
        "provider": source_key,
        "started_at": now.isoformat(),
        "completed_at": now.isoformat(),
        "status": assessment.status,
        "observed_count": current_count,
        "prior_good_count": prior_good_count,
        "coverage_ratio": assessment.coverage_ratio,
        "run_marker": marker,
        "failure_reason": assessment.failure_reason,
        "metadata": {"pipeline": "csv_importer"},
    }
    rows = sb.table("job_source_runs").upsert(
        payload, on_conflict="feed_run_id,company_name,source_key"
    ).execute().data or []
    if not rows:
        rows = sb.table("job_source_runs").select("id").eq(
            "feed_run_id", feed_run_id
        ).eq("company_name", company).eq("source_key", source_key).execute().data or []
    if not rows:
        raise RuntimeError(f"Source run write returned no id for {company}")
    return str(rows[0]["id"])


def _source_key(jobs: list[dict[str, Any]]) -> str:
    first = jobs[0] if jobs else {}
    return str(
        first.get("source_platform") or first.get("ats") or "unknown"
    ).strip().lower() or "unknown"
