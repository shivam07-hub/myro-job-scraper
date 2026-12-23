"""Tell Myro what a run saw about its listings. Myro decides what that means.

`public.record_listing_evidence` (True_Yodha, spec #81) is the one writer of a
listing's live state: this module names what was seen and when, and never a
lifecycle column. A trigger there rejects anything that tries.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import time
from typing import Any, Iterable, Literal


Kind = Literal["listed", "missing"]

_BATCH_SIZE = 200
# An UPDATE behind the RPC that hits the statement timeout (57014) under
# contention is split until it fits; at this size it backs off and retries.
_MIN_SPLIT = 25
_RETRY_DELAYS = (5, 15, 45)
_sleep = time.sleep


def send(
    sb: Any,
    kind: Kind,
    job_ids: Iterable[str],
    *,
    observed_at: datetime,
    source_run_id: str,
) -> Counter[str]:
    """Record one kind of evidence for these jobs; returns the RPC's counts.

    ``observed_at`` is when the company's list was read, not when it is
    published. A run publishes hours later, and anything a user or a check said
    in between is newer and must win.
    """
    ids = sorted({str(job_id) for job_id in job_ids if job_id})
    totals: Counter[str] = Counter()
    for start in range(0, len(ids), _BATCH_SIZE):
        _send(sb, kind, ids[start:start + _BATCH_SIZE], observed_at.isoformat(), source_run_id, totals)
    return totals


def _send(
    sb: Any,
    kind: Kind,
    job_ids: list[str],
    observed_at: str,
    source_run_id: str,
    totals: Counter[str],
    attempt: int = 0,
) -> None:
    """The same evidence twice changes nothing, so splitting and retrying are safe."""
    try:
        counts = sb.rpc("record_listing_evidence", {
            "p_kind": kind,
            "p_job_ids": job_ids,
            "p_observed_at": observed_at,
            "p_source_run_id": source_run_id,
        }).execute().data
    except Exception as exc:
        if not _is_statement_timeout(exc):
            raise
        if len(job_ids) > _MIN_SPLIT:
            middle = len(job_ids) // 2
            _send(sb, kind, job_ids[:middle], observed_at, source_run_id, totals)
            _send(sb, kind, job_ids[middle:], observed_at, source_run_id, totals)
            return
        if attempt >= len(_RETRY_DELAYS):
            raise
        _sleep(_RETRY_DELAYS[attempt])
        _send(sb, kind, job_ids, observed_at, source_run_id, totals, attempt + 1)
        return
    totals.update(counts or {})


def _is_statement_timeout(exc: Exception) -> bool:
    return getattr(exc, "code", None) == "57014" or "statement timeout" in str(exc)
