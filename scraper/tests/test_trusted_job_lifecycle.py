from datetime import datetime, timezone
import json
import os

import postgrest_pages
import trusted_job_lifecycle as lifecycle
from trusted_job_lifecycle import assess_source_run


def test_complete_run_requires_safe_coverage() -> None:
    healthy = assess_source_run(current_count=80, prior_good_count=100)
    collapsed = assess_source_run(current_count=20, prior_good_count=100)

    assert healthy.status == "complete"
    assert healthy.coverage_ratio == 0.8
    assert collapsed.status == "partial"
    assert "coverage" in (collapsed.failure_reason or "")


def test_zero_first_run_is_failed_not_complete() -> None:
    result = assess_source_run(current_count=0, prior_good_count=None)

    assert result.status == "failed"


def test_growth_is_complete_and_coverage_is_capped_for_storage() -> None:
    result = assess_source_run(current_count=37, prior_good_count=36)

    assert result.status == "complete"
    assert result.coverage_ratio == 1.0


def test_source_only_lifecycle_promotes_seen_without_writing_skill_facts(monkeypatch):
    calls = []
    monkeypatch.setattr(lifecycle, "_resolve_company", lambda sb, company: "company-1")
    monkeypatch.setattr(lifecycle, "_fetch_company_jobs", lambda sb, company_id: [])
    monkeypatch.setattr(lifecycle, "_prior_good_count", lambda *_: None)
    monkeypatch.setattr(lifecycle, "_write_source_run", lambda *args, **kwargs: "source-run-1")
    monkeypatch.setattr(lifecycle, "_tag_company", lambda *_: None)
    monkeypatch.setattr(lifecycle.listing_evidence, "send", lambda sb, kind, ids, **_: calls.append(kind))
    monkeypatch.setattr(
        lifecycle,
        "build_company_skill_facts",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not write skill facts")),
    )

    result = lifecycle.sync_company_run(
        object(),
        feed_run_id="feed-run-1",
        company="Example",
        jobs=[{"job_id": "one"}],
        skill_id_map={},
        quality_status="ok",
        dry_run=False,
        write_skill_facts=False,
    )

    assert result.status == "complete"
    assert calls == ["listed", "missing"]


def test_import_run_excludes_rows_not_accepted_by_importer(monkeypatch, tmp_path):
    output = tmp_path / "Example" / "Outputs" / "2026_08_13"
    output.mkdir(parents=True)
    path = output / "jobs.json"
    path.write_text(
        json.dumps([
            {"job_id": "published", "company_name": "Example"},
            {"job_id": "withheld", "company_name": "Example"},
        ]),
        encoding="utf-8",
    )
    seen = []
    monkeypatch.setattr(
        lifecycle,
        "sync_company_run",
        lambda sb, **kwargs: seen.extend(job["job_id"] for job in kwargs["jobs"])
        or lifecycle.SourceRunAssessment("complete", None),
    )

    lifecycle.sync_import_run(
        object(),
        feed_run_id="feed-run-1",
        json_files=[path],
        skill_id_map={},
        eligible_companies={"Example"},
        quality_status="ok",
        dry_run=True,
        eligible_job_ids={"Example": {"published": "published"}},
    )

    assert seen == ["published"]


def test_sync_import_run_does_not_call_retire_rpc(monkeypatch, tmp_path) -> None:
    output = tmp_path / "Example" / "Outputs" / "2026_09_07"
    output.mkdir(parents=True)
    path = output / "jobs.json"
    path.write_text('[{"job_id": "published", "company_name": "Example"}]', encoding="utf-8")

    class _Sb:
        def rpc(self, *args, **kwargs):
            raise AssertionError("physical delete is True_Yodha archive-then-retire")

    monkeypatch.setattr(
        lifecycle,
        "sync_company_run",
        lambda sb, **kwargs: lifecycle.SourceRunAssessment("complete", None),
    )
    summary = lifecycle.sync_import_run(
        _Sb(),
        feed_run_id="feed-run-1",
        json_files=[path],
        skill_id_map={},
        eligible_companies={"Example"},
        quality_status="ok",
        dry_run=False,
        eligible_job_ids={"Example": {"published": "published"}},
    )
    assert summary["complete"] == 1
    assert "retired" not in summary


def test_coverage_floor_is_half_the_last_complete_run() -> None:
    # Decided 2026-10-03: below half the last complete count, assume the scrape
    # broke and demote nothing (EY India Experienced: a 1,300/2,523 half-list
    # demoted 1,129 open jobs under the old 25% floor).
    assert assess_source_run(current_count=49, prior_good_count=100).status == "partial"
    assert assess_source_run(current_count=50, prior_good_count=100).status == "complete"
    assert assess_source_run(current_count=30, prior_good_count=100).status == "partial"


class _CappedJobsTable:
    """PostgREST returns at most 1,000 rows per response, whatever was asked."""

    MAX_ROWS = 1000

    def __init__(self, rows, *, fail_first=0):
        self._rows = rows
        self._start, self._end = 0, None
        self._fail = fail_first

    def select(self, _columns):
        return self

    def eq(self, column, value):
        self._rows = [row for row in self._rows if row[column] == value]
        return self

    def gt(self, column, value):
        self._rows = [row for row in self._rows if row[column] > value]
        return self

    def order(self, column):
        self._rows = sorted(self._rows, key=lambda row: row[column])
        return self

    def range(self, start, end):
        self._start, self._end = start, end
        return self

    def limit(self, count):
        self._start, self._end = 0, count - 1
        return self

    def execute(self):
        if self._fail:
            raise RuntimeError("canceling statement due to statement timeout")
        end = len(self._rows) if self._end is None else self._end + 1
        page = self._rows[self._start:end][: self.MAX_ROWS]
        return type("Response", (), {"data": page})()


def _company_rows(count):
    return [
        {"job_id": f"{i:05d}", "company_id": "big", "is_active": True,
         "listing_confidence": "active", "consecutive_complete_misses": 0}
        for i in range(count)
    ] + [{"job_id": "x", "company_id": "other", "is_active": True,
          "listing_confidence": "active", "consecutive_complete_misses": 0}]


def test_company_jobs_are_read_past_the_1000_row_response_cap() -> None:
    """A company with more rows than one response holds must be read in full,
    or every job past row 1,000 is never compared and never closes."""
    rows = _company_rows(2500)

    class _Sb:
        def table(self, _name):
            return _CappedJobsTable(list(rows))

    fetched = lifecycle._fetch_company_jobs(_Sb(), "big")

    assert len(fetched) == 2500
    assert {row["job_id"] for row in fetched} == {f"{i:05d}" for i in range(2500)}


def test_company_job_page_retries_a_statement_timeout(monkeypatch) -> None:
    """A slow page under load must not fail the whole publication."""
    rows = _company_rows(1500)
    pages = iter([1, 0, 0])  # the first request times out once

    class _Sb:
        def table(self, _name):
            return _CappedJobsTable(list(rows), fail_first=next(pages))

    monkeypatch.setattr(postgrest_pages, "_sleep", lambda _seconds: None)

    assert len(lifecycle._fetch_company_jobs(_Sb(), "big")) == 1500


def test_known_skill_ids_are_read_past_the_1000_row_response_cap() -> None:
    """Siemens has 2,870 skill rows. One reply holds 1,000, so the rest never
    become dormant when a full import refreshes company skill demand."""
    rows = [{"company_id": "big", "skill_id": i} for i in range(1, 1501)]
    rows.append({"company_id": "other", "skill_id": 9999})

    class _Sb:
        def table(self, _name):
            return _CappedJobsTable(list(rows))

    found = lifecycle._known_company_skill_ids(_Sb(), "big")

    assert found == set(range(1, 1501))


def test_known_skill_id_page_retries_a_statement_timeout(monkeypatch) -> None:
    rows = [{"company_id": "big", "skill_id": i} for i in range(1, 1501)]
    pages = iter([1, 0, 0])

    class _Sb:
        def table(self, _name):
            return _CappedJobsTable(list(rows), fail_first=next(pages))

    monkeypatch.setattr(postgrest_pages, "_sleep", lambda _seconds: None)

    assert lifecycle._known_company_skill_ids(_Sb(), "big") == set(range(1, 1501))


def _publish_one(monkeypatch, tmp_path, existing, *, marker_at=None):
    """Drive a company through the lifecycle and return what Myro was told."""
    folder = tmp_path / "Example" / "Outputs" / "2026_12_21"
    folder.mkdir(parents=True)
    path = folder / "jobs.json"
    path.write_text(json.dumps([{"job_id": "seen", "company_name": "Example"}]), encoding="utf-8")
    if marker_at:
        marker = folder / "jobs.complete"
        marker.touch()
        os.utime(marker, (marker_at.timestamp(), marker_at.timestamp()))
    told = {}
    monkeypatch.setattr(lifecycle, "_resolve_company", lambda sb, company: "c1")
    monkeypatch.setattr(lifecycle, "_tag_company", lambda *_: None)
    monkeypatch.setattr(lifecycle, "_fetch_company_jobs", lambda sb, company_id: existing)
    monkeypatch.setattr(lifecycle, "_prior_good_count", lambda *_: 1)
    monkeypatch.setattr(lifecycle, "_write_source_run", lambda *a, **k: "run-1")
    monkeypatch.setattr(
        lifecycle.listing_evidence, "send",
        lambda sb, kind, ids, *, observed_at, source_run_id: told.update({kind: (sorted(ids), observed_at)}),
    )
    lifecycle.sync_import_run(
        object(), feed_run_id="f1", json_files=[path], skill_id_map={},
        eligible_companies={"Example"}, quality_status="ok", dry_run=False, write_skill_facts=False,
    )
    return told


def test_only_a_job_still_shown_can_go_missing(monkeypatch, tmp_path) -> None:
    told = _publish_one(monkeypatch, tmp_path, [
        {"job_id": "seen", "listing_confidence": "active", "is_active": True},
        {"job_id": "gone", "listing_confidence": "active", "is_active": True},
        {"job_id": "hidden", "listing_confidence": "uncertain", "is_active": True},
        {"job_id": "half-open", "listing_confidence": "closed", "is_active": True},
        {"job_id": "closed", "listing_confidence": "closed", "is_active": False},
    ])

    assert told["listed"][0] == ["seen"]
    assert told["missing"][0] == ["gone", "half-open", "hidden"]


def test_evidence_is_dated_when_the_list_was_read_not_when_it_was_published(monkeypatch, tmp_path) -> None:
    """A run publishes hours after it reads. Someone who reports the link dead in
    between is newer, and must win."""
    read_at = datetime(2026, 12, 21, 1, 8, tzinfo=timezone.utc)

    told = _publish_one(monkeypatch, tmp_path, [], marker_at=read_at)

    assert told["listed"][1] == read_at and told["missing"][1] == read_at
