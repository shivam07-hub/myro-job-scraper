"""What the scraper tells Myro about its listings, and nothing else."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

import listing_evidence

READ_AT = datetime(2026, 12, 21, 1, 8, tzinfo=timezone.utc)


class StatementTimeout(Exception):
    code = "57014"


class Myro:
    """Answers `record_listing_evidence`. Any other call is a mistake: the
    database rejects a caller that writes a lifecycle column itself."""

    def __init__(self, limit: int = 10_000, extra_timeouts: int = 0) -> None:
        self.told: list[dict] = []
        self.limit = limit
        self.extra_timeouts = extra_timeouts

    def rpc(self, name, params):
        assert name == "record_listing_evidence"
        db = self

        class Call:
            def execute(self):
                if len(params["p_job_ids"]) > db.limit:
                    raise StatementTimeout("canceling statement due to statement timeout")
                if db.extra_timeouts:
                    db.extra_timeouts -= 1
                    raise StatementTimeout("canceling statement due to statement timeout")
                db.told.append(params)
                return type("R", (), {"data": {"moved": 0, "confirmed": len(params["p_job_ids"]), "skipped": 0}})()

        return Call()

    def ids(self):
        return sorted(i for call in self.told for i in call["p_job_ids"])


def _send(db, ids, kind="listed"):
    return listing_evidence.send(db, kind, ids, observed_at=READ_AT, source_run_id="run-1")


def test_it_says_what_was_seen_when_and_by_which_run() -> None:
    db = Myro()

    assert _send(db, ["b", "a", "a", ""], "missing")["confirmed"] == 2

    assert db.told == [{
        "p_kind": "missing",
        "p_job_ids": ["a", "b"],
        "p_observed_at": "2026-12-21T01:08:00+00:00",
        "p_source_run_id": "run-1",
    }]


def test_nothing_seen_says_nothing() -> None:
    db = Myro()
    _send(db, [])
    assert db.told == []


def test_a_timed_out_batch_is_split_until_it_fits(monkeypatch) -> None:
    monkeypatch.setattr(listing_evidence, "_sleep", lambda _: None)
    db = Myro(limit=30)
    ids = [f"j{i:03d}" for i in range(450)]

    _send(db, ids)

    assert db.ids() == ids


def test_a_small_batch_backs_off_and_retries(monkeypatch) -> None:
    sleeps: list[int] = []
    monkeypatch.setattr(listing_evidence, "_sleep", sleeps.append)
    db = Myro(extra_timeouts=2)

    _send(db, ["a", "b"])

    assert db.ids() == ["a", "b"] and len(sleeps) == 2


def test_a_timeout_that_never_ends_is_raised(monkeypatch) -> None:
    monkeypatch.setattr(listing_evidence, "_sleep", lambda _: None)
    with pytest.raises(StatementTimeout):
        _send(Myro(limit=0), ["a"])


def test_any_other_error_is_not_retried(monkeypatch) -> None:
    monkeypatch.setattr(listing_evidence, "_sleep", lambda _: pytest.fail("no retry"))

    class Refused:
        def rpc(self, *_):
            raise PermissionError("permission denied for function")

    with pytest.raises(PermissionError):
        _send(Refused(), ["a"])
