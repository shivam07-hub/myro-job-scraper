"""What a scrape could not bring back, kept for the publish step.

`main.py` knows which companies were blocked, cut off or empty. The publish step
only sees the folders that were written, so those companies used to vanish: no
row anywhere said they had been tried. One small file per run date carries them
across.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

LOGS_DIR = Path(__file__).resolve().parent.parent / "logs"

#: Reasons that mean the site turned the reader away, not that it has no jobs.
BLOCKED_REASONS = frozenset({"api_blocked", "partial_snapshot", "workday_api_blocked"})


def _path(run_marker: int) -> Path:
    return LOGS_DIR / f"scrape_outcomes_{run_marker}.json"


def write(run_date: str, summary: dict[str, Any]) -> None:
    """Merge this run's unpublished companies into the date's file.

    A later one-company run on the same date replaces what it re-tried: a
    company that now worked is dropped, one that failed again is updated.
    """
    marker = int("".join(ch for ch in run_date if ch.isdigit()))
    kept = {row["company"]: row for row in read(marker)}
    for stat in summary.get("company_stats", []):
        kept.pop(stat.get("company"), None)
    for row in summary.get("unresolved", []):
        if row.get("company"):
            kept[row["company"]] = {
                key: row.get(key) for key in ("company", "ats", "reason", "details")
            }
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    _path(marker).write_text(
        json.dumps(sorted(kept.values(), key=lambda row: row["company"]), ensure_ascii=False, indent=1),
        encoding="utf-8",
    )


def read(run_marker: int) -> list[dict[str, Any]]:
    try:
        rows = json.loads(_path(run_marker).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [row for row in rows if isinstance(row, dict) and row.get("company")]
