"""Which count a run is measured against before it may close missing jobs."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import trusted_job_lifecycle as lifecycle

NOW = datetime(2026, 12, 28, 2, 0, tzinfo=timezone.utc)


class _Runs:
    """The company's last complete run, or none."""

    def __init__(self, count: int | None, days_ago: int = 0) -> None:
        completed = (NOW - timedelta(days=days_ago)).isoformat()
        self.rows = [] if count is None else [{"observed_count": count, "completed_at": completed}]

    def table(self, _name):
        return self

    def __getattr__(self, _name):
        return lambda *_a, **_k: self

    def execute(self):
        return type("Response", (), {"data": self.rows})()


def _live(count: int, days_ago: int, **extra) -> list[dict]:
    seen = int((NOW - timedelta(days=days_ago)).strftime("%Y%m%d"))
    return [{"job_id": f"{days_ago}-{n}", "is_active": True, "last_seen": seen, **extra} for n in range(count)]


def _status(runs: _Runs, existing: list[dict], observed: int) -> str:
    prior = lifecycle._prior_good_count(runs, "company-id", existing, NOW)
    return lifecycle.assess_source_run(current_count=observed, prior_good_count=prior).status


def test_a_recent_full_count_is_still_the_measure() -> None:
    # One short week is a broken read until proven otherwise.
    assert _status(_Runs(482, days_ago=7), _live(17, 0), observed=17) == "partial"


def test_a_company_that_shrank_recovers_once_the_old_count_expires() -> None:
    # ANZ Bank: 482 in July, 17 to 19 a week since. It was partial on every run.
    existing = _live(17, 0) + _live(5, 7) + _live(30, 21)
    assert _status(_Runs(482, days_ago=170), existing, observed=17) == "complete"


def test_a_blocked_read_does_not_close_recently_seen_jobs() -> None:
    # Barclays: the site let one page through; 70 jobs were seen the week before.
    existing = _live(1, 0) + _live(70, 7)
    assert _status(_Runs(287, days_ago=35), existing, observed=1) == "partial"


def test_closed_and_undated_rows_are_not_counted() -> None:
    existing = _live(3, 0) + _live(50, 7, is_active=False) + _live(50, 7, last_seen=None)
    existing = [{**row, "job_id": str(n)} for n, row in enumerate(existing)]
    assert lifecycle._prior_good_count(_Runs(18, days_ago=100), "c", existing, NOW) == 3


def test_a_company_with_no_complete_run_has_no_measure() -> None:
    assert lifecycle._prior_good_count(_Runs(None), "c", _live(9, 7), NOW) is None
