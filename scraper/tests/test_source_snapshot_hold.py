"""A posting this run could not read never replaces a description Myro already shows.

2026-12-11: 14 of 14 sampled Accenture postings that had real text in earlier
runs were re-listed after a blocked read and published with the "No JD
provided" placeholder over it.
"""
from __future__ import annotations

from collections import Counter

from postgrest.exceptions import APIError

from csv_importer import _upsert_jobs
from schema import MISSING_JD_NOTE, lacks_description
from source_snapshot import hold_known_descriptions
from ingest_contract import refuse_what_postgres_refuses

REAL = "Build reliable data platforms using Python and SQL for analytics workloads. Own Airflow DAGs."


class Jobs:
    """The `jobs` table as far as the guard reads it, plus the RPC it writes through."""

    def __init__(self, stored: dict[str, str], fail_over: int | None = None) -> None:
        self.stored = stored          # job_id -> job_description now in Supabase
        self.fail_over = fail_over
        self.lookups: list[list[str]] = []
        self.rpc_batches: list[list[dict]] = []
        self._ids: list[str] = []
        self._guarded = False

    def table(self, name):
        assert name == "jobs"
        self._ids, self._guarded = [], False
        return self

    def select(self, *_a, **_k):
        return self

    def in_(self, _column, values):
        self._ids = list(values)
        return self

    def like(self, column, pattern):
        assert column == "job_description" and set(pattern[:-1]) == {"_"} and pattern.endswith("*")
        self._guarded = True
        self._min = len(pattern) - 1
        return self

    def neq(self, column, value):
        assert column == "job_description" and value == MISSING_JD_NOTE
        return self

    def execute(self):
        if not self._guarded:  # the importer's existing job_summary read
            return type("R", (), {"data": []})()
        self.lookups.append(list(self._ids))
        if self.fail_over is not None and len(self._ids) > self.fail_over:
            raise APIError({"message": "canceling statement due to statement timeout", "code": "57014",
                            "hint": None, "details": None})
        data = [{"job_id": i} for i in self._ids
                if i in self.stored and not lacks_description(self.stored[i])]
        return type("R", (), {"data": data})()

    def rpc(self, name, params):
        assert name == "ingest_job_observations"
        refuse_what_postgres_refuses(params["p_rows"])
        self.rpc_batches.append(params["p_rows"])
        return type("C", (), {"execute": lambda s: type("R", (), {"data": {}})()})()


def _row(job_id, description=REAL, **extra):
    return {"job_id": job_id, "job_title": "Engineer", "job_description": description,
            "last_seen": 20261214, "first_seen": 20261214, "batch_date": 20261214, "is_active": True, **extra}


def test_a_row_with_no_text_becomes_a_sighting_when_myro_already_has_text():
    sb = Jobs({"a": REAL})
    rows, held = hold_known_descriptions(sb, [_row("a", MISSING_JD_NOTE, source_content_hash="x", career_band=None)])
    assert held == 1
    assert rows == [{"job_id": "a", "last_seen": 20261214, "batch_date": 20261214}]


def test_a_held_row_still_brings_the_new_link_and_nothing_derived_from_text():
    """NXP moved to a new address. Its jobs whose text could not be read kept the
    old link, which opens an error page."""
    moved = "https://nxp.myworkdayjobs.com/careers/job/Pune/Engineer_R-1"
    row = _row("a", MISSING_JD_NOTE, apply_url=moved, source_url="https://nxp.myworkdayjobs.com/x",
               source_content_hash="x", career_band=None, seniority_level="mid", job_summary="s")

    (held,), _count = hold_known_descriptions(Jobs({"a": REAL}), [row])

    assert held["apply_url"] == moved
    assert set(held) == {"job_id", "apply_url", "source_url", "last_seen", "batch_date"}


def test_an_empty_link_never_replaces_a_real_one():
    (held,), _count = hold_known_descriptions(Jobs({"a": REAL}), [_row("a", MISSING_JD_NOTE, apply_url="", source_url=None)])

    assert set(held) == {"job_id", "last_seen", "batch_date"}


def test_new_jobs_and_jobs_that_never_had_text_are_written_normally():
    sb = Jobs({"never": MISSING_JD_NOTE})
    incoming = [_row("new", MISSING_JD_NOTE), _row("never", MISSING_JD_NOTE)]
    rows, held = hold_known_descriptions(sb, incoming)
    assert held == 0 and rows == incoming


def test_a_row_with_text_is_never_held_and_never_looked_up():
    sb = Jobs({"a": REAL})
    incoming = [_row("a", REAL + " Updated.")]
    rows, held = hold_known_descriptions(sb, incoming)
    assert held == 0 and rows == incoming and sb.lookups == []


def test_a_description_too_short_to_be_one_counts_as_none():
    sb = Jobs({"a": REAL})
    rows, held = hold_known_descriptions(sb, [_row("a", "TBD")])
    assert held == 1


def test_the_lookup_asks_for_ids_in_pages_and_splits_on_a_timeout():
    sb = Jobs({f"j{i}": REAL for i in range(250)}, fail_over=30)
    rows, held = hold_known_descriptions(sb, [_row(f"j{i}", MISSING_JD_NOTE) for i in range(250)])
    assert held == 250
    assert all(len(ids) <= 100 for ids in sb.lookups)


def test_a_failed_lookup_stops_the_publish_instead_of_writing_blind():
    class Broken(Jobs):
        def execute(self):
            raise RuntimeError("network down")

    try:
        hold_known_descriptions(Broken({}), [_row("a", MISSING_JD_NOTE)])
    except RuntimeError:
        return
    raise AssertionError("a lookup that cannot be answered must not be skipped")


def test_the_importer_writes_the_held_row_as_its_own_sighting_batch():
    sb = Jobs({"had-text": REAL, "never": MISSING_JD_NOTE})
    jobs = [
        {"job_id": "had-text", "job_title": "Engineer", "job_description": MISSING_JD_NOTE,
         "company_name": "Acme", "industry": "Technology", "location": "Bengaluru, India", "batch_date": 20261214},
        {"job_id": "never", "job_title": "Analyst", "job_description": MISSING_JD_NOTE,
         "company_name": "Acme", "industry": "Technology", "location": "Bengaluru, India", "batch_date": 20261214},
        {"job_id": "fresh", "job_title": "Chef", "job_description": REAL,
         "company_name": "Acme", "industry": "Technology", "location": "Bengaluru, India", "batch_date": 20261214},
    ]
    _upsert_jobs(sb, jobs, 20261214, Counter(), source_only=True, supports_forward_enrichment=True)

    written = [row for batch in sb.rpc_batches for row in batch]
    held = next(r for r in written if r["job_id"] == "had-text")
    assert set(held) == {"job_id", "last_seen", "batch_date"}
    for other in ("never", "fresh"):
        row = next(r for r in written if r["job_id"] == other)
        assert "job_description" in row and "source_content_hash" in row
    for batch in sb.rpc_batches:  # still one key set per RPC call
        assert len({frozenset(r) for r in batch}) == 1
