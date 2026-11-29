"""Postings behind role cards: public.job_postings (sql/create_job_postings.sql).

A role card is one `jobs` row; its postings carry each opening's own city,
apply link and sightings. After the card lifecycle runs for a company:

- every posting this run saw is written open, pointing at its card;
- after a complete run, an open posting this run did not see is closed.

A partial run closes nothing, the same rule as `jobs`. `first_seen` is held
by a trigger, so a re-sighting never moves discovery.
"""
from __future__ import annotations

from datetime import datetime
import logging
from typing import Any

from postgrest_pages import read_all_rows

TABLE = "job_postings"
_BATCH_SIZE = 500
_CLOSE_BATCH = 200  # ids ride in the request URL
_PAGE_SIZE = 1000
log = logging.getLogger("job_postings")


def posting_rows(
    cards: list[dict[str, Any]],
    *,
    company: str,
    source_run_id: str | None,
    now: datetime,
) -> list[dict[str, Any]]:
    """Rows for job_postings, one per posting id (the last card wins a duplicate)."""
    timestamp = now.isoformat()
    rows: dict[str, dict[str, Any]] = {}
    for card in cards:
        for posting in card.get("_postings") or []:
            posting_id = str(posting.get("posting_id") or "").strip()
            if not posting_id:
                continue
            rows[posting_id] = {
                "company_name": company,
                "posting_id": posting_id,
                "card_job_id": str(card["job_id"]),
                "job_title": str(posting.get("job_title") or card.get("job_title") or ""),
                "location_raw": posting.get("location_raw"),
                "location_city": posting.get("location_city"),
                "location_country": posting.get("location_country"),
                "apply_url": str(posting.get("apply_url") or card.get("apply_url") or ""),
                "date_posted": posting.get("date_posted"),
                "first_seen": timestamp,  # INSERT only: trigger keeps the old value
                "last_seen": timestamp,
                "closed_at": None,
                "last_source_run_id": source_run_id,
            }
    return list(rows.values())


def sync_company_postings(
    sb: Any,
    *,
    company: str,
    cards: list[dict[str, Any]],
    source_run_id: str | None,
    complete: bool,
    now: datetime,
) -> dict[str, int]:
    # source_snapshot imports the lifecycle, which imports this module.
    from source_snapshot import upsert_rows

    rows = posting_rows(cards, company=company, source_run_id=source_run_id, now=now)
    for i in range(0, len(rows), _BATCH_SIZE):
        upsert_rows(sb, TABLE, rows[i:i + _BATCH_SIZE], on_conflict="company_name,posting_id")
    closed = 0
    if complete:
        seen = {row["posting_id"] for row in rows}
        open_rows = read_all_rows(
            lambda: sb.table(TABLE).select("posting_id")
            .eq("company_name", company)
            .is_("closed_at", "null"),
            order_column="posting_id",
            page_size=_PAGE_SIZE,
        )
        missing = [r["posting_id"] for r in open_rows if r["posting_id"] not in seen]
        for i in range(0, len(missing), _CLOSE_BATCH):
            batch = missing[i:i + _CLOSE_BATCH]
            sb.table(TABLE).update({"closed_at": now.isoformat()}).eq(
                "company_name", company
            ).in_("posting_id", batch).execute()
        closed = len(missing)
    log.info(
        "Postings %s: %s open, %s closed%s",
        company, len(rows), closed, "" if complete else " (partial run: none closed)",
    )
    return {"open": len(rows), "closed": closed}
