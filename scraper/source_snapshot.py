"""Source snapshot writer — source-owned jobs writes and feed close.

Callers pass sparse source rows. This module owns PostgREST's uniform-keys
invariant (an omitted key in a mixed batch becomes NULL on conflict). Feed
close says which postings the run saw and which it did not. Whether a listing is
live is decided by True_Yodha (`listing_evidence`), and so is its removal.
"""
from __future__ import annotations

import logging
import time
from collections import Counter
from typing import Any, Callable

import httpx
from postgrest.exceptions import APIError

from job_summary import extractive_job_summary
from postgrest_pages import read_all_rows
from schema import MIN_JOB_DESCRIPTION_LEN, MISSING_JD_NOTE, lacks_description
from trusted_job_lifecycle import sync_import_run

log = logging.getLogger("source_snapshot")

# Each row carries the job description. 200 stays under the 1,000-row cap
# and under the statement timeout that wide pages hit at 1,000.
_SUMMARY_PAGE = 200
_SUMMARY_COLUMNS = "job_id,job_title,job_description,job_summary"
_TRANSIENT_BACKEND_CODES = frozenset({"PGRST000", "PGRST002", "PGRST003", "53300", "57P03"})
_TRANSIENT_BACKOFF_SECONDS = (10, 20, 30)


def is_statement_timeout(exc: Exception) -> bool:
    return isinstance(exc, APIError) and getattr(exc, "code", None) == "57014"


def is_transient_backend_error(exc: Exception) -> bool:
    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException)):
        return True
    return isinstance(exc, APIError) and getattr(exc, "code", None) in _TRANSIENT_BACKEND_CODES


def _key_set_groups(rows: list[dict]) -> list[list[dict]]:
    groups: dict[frozenset[str], list[dict]] = {}
    for row in rows:
        groups.setdefault(frozenset(row.keys()), []).append(row)
    return list(groups.values())


def _split_on_timeout(
    rows: list[dict],
    write: Callable[[list[dict]], None],
    label: str,
    *,
    sleep: Callable[[float], object] = time.sleep,
) -> None:
    if not rows:
        return
    transient_attempts = 0
    while True:
        try:
            write(rows)
            return
        except Exception as exc:
            if is_transient_backend_error(exc) and transient_attempts < len(_TRANSIENT_BACKOFF_SECONDS):
                delay = _TRANSIENT_BACKOFF_SECONDS[transient_attempts]
                transient_attempts += 1
                log.warning(
                    "%s hit transient backend error (%s); backing off %ss before retry %s/%s",
                    label,
                    getattr(exc, "code", None) or exc.__class__.__name__,
                    delay,
                    transient_attempts,
                    len(_TRANSIENT_BACKOFF_SECONDS),
                )
                sleep(delay)
                continue
            if not is_statement_timeout(exc) or len(rows) == 1:
                raise
            mid = max(1, len(rows) // 2)
            log.warning(
                "%s timed out for %s rows; retrying as %s + %s",
                label,
                len(rows),
                mid,
                len(rows) - mid,
            )
            _split_on_timeout(rows[:mid], write, label, sleep=sleep)
            _split_on_timeout(rows[mid:], write, label, sleep=sleep)
            return


def upsert_rows(
    sb: Any,
    table_name: str,
    rows: list[dict],
    *,
    on_conflict: str,
    ignore_duplicates: bool = False,
) -> None:
    """Upsert rows without letting omitted keys NULL out siblings.

    Groups by key-set so each PostgREST request is homogeneous, then
    timeout-splits each group.
    """

    def write(batch: list[dict]) -> None:
        sb.table(table_name).upsert(
            batch,
            on_conflict=on_conflict,
            ignore_duplicates=ignore_duplicates,
        ).execute()

    for group in _key_set_groups(rows):
        _split_on_timeout(group, write, f"{table_name} upsert")


def ingest_jobs(
    sb: Any,
    rows: list[dict],
    *,
    listed_at: str | None = None,
    sleep: Callable[[float], object] = time.sleep,
) -> Counter[str]:
    """Write source rows to `jobs` through True_Yodha's `ingest_job_observations`.

    A PostgREST upsert rewrote every re-observed row: the description again,
    an entry in every index, three triggers. On 2026-11-02 that was ~58k rows,
    about nine in ten unchanged, and it drained the database's disk IO budget.
    The RPC writes a changed row in full, gives an unchanged row only its
    sighting stamps (`last_seen`, `batch_date`), and leaves a row that is already
    current alone. A new or closed posting is live in that same write. Same key-set rule and timeout split as
    `upsert_rows`. Returns the RPC's counts summed over every call.
    """
    totals: Counter[str] = Counter()

    def write(batch: list[dict]) -> None:
        params = {"p_rows": batch, **({"p_listed_at": listed_at} if listed_at else {})}
        totals.update(sb.rpc("ingest_job_observations", params).execute().data or {})

    for group in _key_set_groups(rows):
        _split_on_timeout(group, write, "jobs ingest", sleep=sleep)
    return totals


# What a posting with no description this run still tells us: it is open, and
# where to apply. Both come from the company's list. NXP moved its site and 24
# live jobs kept opening the old address until this carried the link
# (2026-12-24). Nothing derived from the description may be here.
_SIGHTING_KEYS = ("job_id", "apply_url", "source_url", "last_seen", "batch_date")
_HELD_LOOKUP_PAGE = 100


def _ids_holding_a_description(sb: Any, job_ids: list[str]) -> set[str]:
    """Which of these jobs already carry a real description (ids only, no text)."""
    held: set[str] = set()

    def read(chunk: list[str]) -> None:
        rows = (
            sb.table("jobs")
            .select("job_id")
            .in_("job_id", chunk)
            .like("job_description", "_" * MIN_JOB_DESCRIPTION_LEN + "*")
            .neq("job_description", MISSING_JD_NOTE)
            .execute()
        ).data or []
        held.update(str(row.get("job_id")) for row in rows if row.get("job_id"))

    for i in range(0, len(job_ids), _HELD_LOOKUP_PAGE):
        _split_on_timeout(job_ids[i:i + _HELD_LOOKUP_PAGE], read, "jobs description lookup")
    return held


def hold_known_descriptions(sb: Any, rows: list[dict]) -> tuple[list[dict], int]:
    """A posting this run could not read never replaces one Myro already shows.

    A row whose description is empty or the "No JD provided" placeholder (the
    read was blocked, failed, or the page has none) must not overwrite a real
    description, nor the hashes, band, seniority and summary computed from the
    placeholder. If the job already holds a real description, the row becomes a
    sighting only: it stays open, its link is kept current, and everything else is
    left as it was. A new
    job, or one that never had text, is written normally.

    Returns the rows to write and how many were held. Fails if the lookup
    cannot be answered, rather than writing placeholders blind.
    """
    blank_ids = [str(row["job_id"]) for row in rows if row.get("job_id") and lacks_description(row.get("job_description"))]
    if not blank_ids:
        return rows, 0
    holding = _ids_holding_a_description(sb, blank_ids)
    if not holding:
        return rows, 0
    out: list[dict] = []
    held = 0
    for row in rows:
        if str(row.get("job_id")) in holding and lacks_description(row.get("job_description")):
            # An empty link is a link we did not get, never a reason to drop one.
            out.append({key: row[key] for key in _SIGHTING_KEYS if row.get(key) not in (None, "")})
            held += 1
        else:
            out.append(row)
    return out, held


def finalize_source_snapshot(
    sb: Any,
    *,
    feed_run_id: str,
    json_files: list,
    skill_id_map: dict[str, int],
    eligible_companies: set[str],
    quality_status: str,
    dry_run: bool,
    write_skill_facts: bool = True,
    eligible_job_ids: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Say what every published company's list showed and did not show.

    Only a listing's own company can close it here. A job nobody has confirmed
    for 30 days is hidden by Myro's own daily step, so a company that failed to
    import no longer decides anything about the others.
    """
    return sync_import_run(
        sb,
        feed_run_id=feed_run_id,
        json_files=json_files,
        skill_id_map=skill_id_map,
        eligible_companies=eligible_companies,
        quality_status=quality_status,
        dry_run=dry_run,
        write_skill_facts=write_skill_facts,
        eligible_job_ids=eligible_job_ids,
    )


def fill_blank_summaries(
    sb: Any,
    *,
    company: str,
    job_ids: list[str] | None = None,
) -> int:
    """Write extractive card copy onto rows whose job_summary is empty.

    Does not touch role_domain or other model-owned columns. LLM wording
    already lost cannot be restored here.
    """
    rows = _summary_rows(sb, company=company, job_ids=job_ids)
    changed = 0
    for row in rows:
        if str(row.get("job_summary") or "").strip():
            continue
        job_id = str(row.get("job_id") or "")
        if not job_id:
            continue
        desc = str(row.get("job_description") or "")
        summary = extractive_job_summary(
            str(row.get("job_title") or ""),
            desc,
            metadata_only=len(desc.strip()) < MIN_JOB_DESCRIPTION_LEN,
        )
        if not summary:
            continue
        sb.table("jobs").update({"job_summary": summary}).eq("job_id", job_id).execute()
        changed += 1
    return changed


def _summary_rows(
    sb: Any,
    *,
    company: str,
    job_ids: list[str] | None,
) -> list[dict[str, Any]]:
    """Every job for this company name.

    Company name and company id are different sets (Axis Bank is 17,657 by
    name and 16,759 by id), so this read cannot use idx_jobs_company_id_job_id.
    Keyset pages need idx_jobs_company_name_job_id
    (sql/add_jobs_company_name_job_id_index.sql). A caller that already has
    ids is chunked, because one ``in`` list is still capped at 1,000 rows.
    """
    if job_ids:
        rows: list[dict[str, Any]] = []
        for start in range(0, len(job_ids), _SUMMARY_PAGE):
            chunk = job_ids[start:start + _SUMMARY_PAGE]
            rows.extend(
                sb.table("jobs")
                .select(_SUMMARY_COLUMNS)
                .eq("company_name", company)
                .in_("job_id", chunk)
                .execute()
                .data
                or []
            )
        return rows
    return read_all_rows(
        lambda: sb.table("jobs").select(_SUMMARY_COLUMNS).eq("company_name", company),
        order_column="job_id",
        page_size=_SUMMARY_PAGE,
    )
