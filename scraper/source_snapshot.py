"""Source snapshot writer — source-owned jobs writes and feed close.

Callers pass sparse source rows. This module owns PostgREST's uniform-keys
invariant (an omitted key in a mixed batch becomes NULL on conflict). Feed
close records presence and age-delists ghosts; physical unload is True_Yodha's
archive-then-delete after a one-hour quarantine.
"""
from __future__ import annotations

import logging
from collections import Counter
from typing import Any, Callable

from postgrest.exceptions import APIError

from job_summary import extractive_job_summary
from postgrest_pages import read_all_rows
from schema import MIN_JOB_DESCRIPTION_LEN, MISSING_JD_NOTE, lacks_description
from trusted_job_lifecycle import AGE_STALE_DAYS, delist_stale_jobs, sync_import_run

log = logging.getLogger("source_snapshot")

# Each row carries the job description. 200 stays under the 1,000-row cap
# and under the statement timeout that wide pages hit at 1,000.
_SUMMARY_PAGE = 200
_SUMMARY_COLUMNS = "job_id,job_title,job_description,job_summary"


def is_statement_timeout(exc: Exception) -> bool:
    return isinstance(exc, APIError) and getattr(exc, "code", None) == "57014"


def _key_set_groups(rows: list[dict]) -> list[list[dict]]:
    groups: dict[frozenset[str], list[dict]] = {}
    for row in rows:
        groups.setdefault(frozenset(row.keys()), []).append(row)
    return list(groups.values())


def _split_on_timeout(rows: list[dict], write: Callable[[list[dict]], None], label: str) -> None:
    if not rows:
        return
    try:
        write(rows)
    except Exception as exc:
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
        _split_on_timeout(rows[:mid], write, label)
        _split_on_timeout(rows[mid:], write, label)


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


def ingest_jobs(sb: Any, rows: list[dict]) -> Counter[str]:
    """Write source rows to `jobs` through True_Yodha's `ingest_job_observations`.

    A PostgREST upsert rewrote every re-observed row: the description again,
    an entry in every index, three triggers. On 2026-11-02 that was ~58k rows,
    about nine in ten unchanged, and it drained the database's disk IO budget.
    The RPC writes a changed row in full, gives an unchanged row only its
    sighting stamps (`last_seen`, `batch_date`, `is_active`), and leaves a row
    that is already current alone. Same key-set rule and timeout split as
    `upsert_rows`. Returns the RPC's counts summed over every call.
    """
    totals: Counter[str] = Counter()

    def write(batch: list[dict]) -> None:
        totals.update(sb.rpc("ingest_job_observations", {"p_rows": batch}).execute().data or {})

    for group in _key_set_groups(rows):
        _split_on_timeout(group, write, "jobs ingest")
    return totals


# A posting with no description this run is evidence it is still open, nothing
# more: these are the only columns such a row may change on a job that exists.
_SIGHTING_KEYS = ("job_id", "last_seen", "batch_date", "is_active")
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
    sighting only: it stays open, and everything else is left as it was. A new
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
            out.append({key: row[key] for key in _SIGHTING_KEYS if key in row})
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
    company_scope: str | None = None,
    failed_imports: list[str] | None = None,
    role_cards: dict[str, list[dict]] | None = None,
) -> dict[str, Any]:
    """Seen/missing lifecycle, then full-scope age delist.

    Physical delete is True_Yodha's archive-then-retire after one hour.
    ``company_scope`` (a ``--company`` canary) skips the 30-day age backstop.
    So do ``failed_imports``: those rows are old only because this run could
    not refresh them, so age proves nothing about the listing.

    A failed age delist is recorded as ``{"failed": True, "error": ...}``,
    not raised. Every company has published by then, and the analytics
    refresh and Stage A hand-off after it belong to the whole run
    (2026-11-27..29: an 8s timeout here skipped both). The next full-scope
    publish closes the same rows, since the cutoff only moves forward.
    """
    summary: dict[str, Any] = sync_import_run(
        sb,
        feed_run_id=feed_run_id,
        json_files=json_files,
        skill_id_map=skill_id_map,
        eligible_companies=eligible_companies,
        quality_status=quality_status,
        dry_run=dry_run,
        write_skill_facts=write_skill_facts,
        eligible_job_ids=eligible_job_ids,
        role_cards=role_cards,
    )
    if company_scope:
        summary["age_delist"] = {"skipped": True, "reason": "company_scope"}
    elif failed_imports:
        summary["age_delist"] = {"skipped": True, "reason": "failed_imports"}
    else:
        try:
            stale = delist_stale_jobs(sb, dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001 — recorded, the caller fails the run last
            error = f"{type(exc).__name__}: {exc}"[:500]
            log.error("Age delist (%sd) failed; nothing after it is skipped: %s", AGE_STALE_DAYS, error)
            summary["age_delist"] = {"failed": True, "error": error}
            return summary
        summary["age_delist"] = stale
        log.info(
            "Age delist (%sd): cutoff=%s candidates=%s changed=%s",
            AGE_STALE_DAYS,
            stale.get("cutoff"),
            stale.get("candidates"),
            stale.get("changed"),
        )
    return summary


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
