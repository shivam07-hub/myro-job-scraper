"""The part of `ingest_job_observations` a fake must not be kinder than.

On 2026-12-12 a fake that accepted any row let four-column sightings ship. The
real function tried to insert them and 16 of 251 companies failed to import.
The rules themselves are tested on Postgres in True_Yodha
(`database/tests/listing_evidence.sql`).
"""
from __future__ import annotations

STAMPS = {"job_id", "first_seen", "last_seen", "batch_date"}
REQUIRED = {"job_title", "job_description", "company_name"}


def refuse_what_postgres_refuses(rows: list[dict]) -> None:
    assert len({frozenset(row) for row in rows}) == 1, "rows in one batch must share one key set"
    keys = set(rows[0])
    assert "is_active" not in keys, "a listing's live state is never written as content"
    if keys - STAMPS:
        assert REQUIRED <= keys, f"null value in column {sorted(REQUIRED - keys)[0]!r} (23502)"
