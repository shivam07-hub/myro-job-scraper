"""Read each description once (providers/_description_reuse.py)."""
from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from providers import _description_reuse as dr
from providers._description_reuse import CACHED, SHARED, DescriptionReuse
from schema import MISSING_JD_NOTE

PARSER = "ripplehire/1"
TODAY = date(2026, 11, 30)
TELLER = "Serve customers at the branch counter and handle cash. " * 4
OFFICER = "Grow relationships with branch customers across products. " * 4


def _row(job_id, title="Branch:Teller", place="Patratu", description=TELLER, **extra):
    return {
        "job_id": job_id,
        "job_title": title,
        "location_raw": place,
        "job_description": description,
        "source_platform": "RippleHire",
        **extra,
    }


def _write(base, folder, rows, complete=True):
    path = base / "Axis_Bank" / "Outputs" / folder
    path.mkdir(parents=True)
    (path / "jobs.json").write_text(json.dumps(rows))
    if complete:
        (path / "jobs.complete").write_text("{}")
    return path


def _load(base, today=TODAY, **kw):
    return DescriptionReuse.load(
        "Axis Bank", parser=PARSER, platform="RippleHire", legacy_parser=PARSER,
        output_base=base, enabled=True, today=today, **kw,
    )


FOLDER_DAY = date(2026, 11, 20)  # the run date of the cache folders written below


def _not_due(job_id, period):
    """A date on which this posting is not in its rolling refresh slot: the cache's own day."""
    return FOLDER_DAY


def _due_day(job_id, period):
    """A date on which this posting is in its slot: a full period after the cache."""
    return FOLDER_DAY + timedelta(days=period)


# ── where the cache comes from ───────────────────────────────────────────────

def test_cache_is_the_newest_complete_folder(tmp_path):
    _write(tmp_path, "2026_11_01", [_row("1", description=OFFICER)])
    _write(tmp_path, "2026_11_20", [_row("1")])
    _write(tmp_path, "2026_11_29", [_row("1", description="half-written run " * 10)], complete=False)
    reuse = _load(tmp_path, today=_not_due("1", dr.REFRESH_DAYS))
    assert reuse.lookup("1", "Branch:Teller", "Patratu") == (TELLER, CACHED)
    assert reuse.source.endswith("2026_11_20")


def test_no_cache_reads_everything(tmp_path):
    reuse = _load(tmp_path)
    assert reuse.lookup("1", "Branch:Teller", "Patratu") is None


def test_corrupt_cache_reads_everything(tmp_path):
    path = _write(tmp_path, "2026_11_20", [])
    (path / "jobs.json").write_text("{not json")
    assert _load(tmp_path).lookup("1", "Branch:Teller", "Patratu") is None


def test_switched_off_reads_everything(tmp_path):
    _write(tmp_path, "2026_11_20", [_row("1")])
    reuse = DescriptionReuse.load(
        "Axis Bank", parser=PARSER, platform="RippleHire", legacy_parser=PARSER,
        output_base=tmp_path, enabled=False, today=_not_due("1", dr.REFRESH_DAYS),
    )
    assert reuse.lookup("1", "Branch:Teller", "Patratu") is None


def test_rows_from_another_parser_or_board_are_not_reused(tmp_path):
    _write(tmp_path, "2026_11_20", [
        _row("1", description_parser="ripplehire/0"),
        _row("2", source_platform="Oracle"),
        _row("3"),  # no stamp: written by the legacy parser
    ])
    reuse = _load(tmp_path, today=FOLDER_DAY)
    assert reuse.lookup("1", "Branch:Teller", "Patratu") is None
    assert reuse.lookup("2", "Branch:Teller", "Patratu") is None
    assert reuse.lookup("3", "Branch:Teller", "Patratu") == (TELLER, CACHED)


# ── known postings ───────────────────────────────────────────────────────────

def test_edited_title_or_place_is_read_again(tmp_path):
    _write(tmp_path, "2026_11_20", [_row("1")])
    reuse = _load(tmp_path, today=_not_due("1", dr.REFRESH_DAYS))
    assert reuse.lookup("1", "Branch:Teller", " patratu ") == (TELLER, CACHED)
    assert reuse.lookup("1", "Branch:Head Teller", "Patratu") is None
    assert reuse.lookup("1", "Branch:Teller", "Ranchi") is None


def test_rolling_refresh_reads_a_known_posting_again(tmp_path):
    _write(tmp_path, "2026_11_20", [_row("1")])
    reuse = _load(tmp_path, today=_due_day("1", dr.REFRESH_DAYS))
    assert reuse.lookup("1", "Branch:Teller", "Patratu") is None


def test_every_posting_is_due_once_per_refresh_window():
    days = [TODAY + timedelta(days=n) for n in range(dr.REFRESH_DAYS)]
    for job_id in ("1", "776735", "abc"):
        assert sum(dr._due(job_id, dr.REFRESH_DAYS, d) for d in days) == 1


def test_a_page_with_no_description_is_retried_weekly_not_daily(tmp_path):
    _write(tmp_path, "2026_11_20", [_row("1", description=MISSING_JD_NOTE)])
    quiet = _load(tmp_path, today=_not_due("1", dr.EMPTY_RETRY_DAYS))
    assert quiet.lookup("1", "Branch:Teller", "Patratu") == ("", CACHED)
    retry = _load(tmp_path, today=_due_day("1", dr.EMPTY_RETRY_DAYS))
    assert retry.lookup("1", "Branch:Teller", "Patratu") is None


def test_a_changed_description_is_counted_on_re_read(tmp_path):
    _write(tmp_path, "2026_11_20", [_row("1")])
    reuse = _load(tmp_path)
    reuse.fetched("1", "Branch:Teller", OFFICER)
    assert reuse.counts["changed"] == 1


# ── new postings of a shared role ────────────────────────────────────────────

def _tellers(n, *, extra=()):
    return [_row(str(i)) for i in range(n)] + list(extra)


def test_new_posting_shares_the_role_text_after_one_fetch_matches(tmp_path):
    _write(tmp_path, "2026_11_20", _tellers(5))
    reuse = _load(tmp_path)
    assert reuse.lookup("new-1", "branch:teller", "Ranchi") is None  # fetched first
    reuse.fetched("new-1", "branch:teller", TELLER + "  ")
    assert reuse.lookup("new-2", "Branch:Teller", "Dhanbad") == (TELLER, SHARED)


def test_only_a_new_posting_can_prove_the_role_text(tmp_path):
    # A re-read old posting may keep a template new postings no longer use.
    _write(tmp_path, "2026_11_20", _tellers(5))
    reuse = _load(tmp_path)
    reuse.fetched("0", "Branch:Teller", TELLER)  # refresh of a known posting
    assert reuse.lookup("new-1", "Branch:Teller", "Ranchi") is None


def test_a_fetched_mismatch_stops_the_role_sharing(tmp_path):
    _write(tmp_path, "2026_11_20", _tellers(5))
    reuse = _load(tmp_path)
    reuse.fetched("new-1", "Branch:Teller", TELLER)
    reuse.fetched("new-2", "Branch:Teller", OFFICER)
    assert reuse.lookup("new-3", "Branch:Teller", "Ranchi") is None
    reuse.fetched("new-3", "Branch:Teller", TELLER)
    assert reuse.lookup("new-4", "Branch:Teller", "Ranchi") is None


def test_a_role_with_too_few_postings_does_not_share(tmp_path):
    _write(tmp_path, "2026_11_20", _tellers(4))
    reuse = _load(tmp_path)
    reuse.fetched("new-1", "Branch:Teller", TELLER)
    assert reuse.lookup("new-2", "Branch:Teller", "Ranchi") is None


@pytest.mark.parametrize("odd,shares", [(1, True), (2, False)])
def test_a_role_shares_only_at_95_percent_one_text(tmp_path, odd, shares):
    rows = _tellers(20 - odd, extra=[_row(f"odd-{i}", description=OFFICER) for i in range(odd)])
    _write(tmp_path, "2026_11_20", rows)
    reuse = _load(tmp_path)
    reuse.fetched("new-1", "Branch:Teller", TELLER)
    assert (reuse.lookup("new-2", "Branch:Teller", "Ranchi") is not None) is shares


def test_postings_with_no_description_count_against_sharing(tmp_path):
    # Half the role's pages are empty: a new posting may be one of those, so
    # it must not be handed another posting's text.
    rows = _tellers(5, extra=[_row(f"e{i}", description=MISSING_JD_NOTE) for i in range(5)])
    _write(tmp_path, "2026_11_20", rows)
    reuse = _load(tmp_path)
    reuse.fetched("new-1", "Branch:Teller", TELLER)
    assert reuse.lookup("new-2", "Branch:Teller", "Ranchi") is None


def test_a_failed_read_is_never_reused_as_an_empty_page(tmp_path):
    _write(tmp_path, "2026_11_20", [_row("1", description=MISSING_JD_NOTE, description_source="fetch_failed")])
    reuse = _load(tmp_path, today=_not_due("1", dr.EMPTY_RETRY_DAYS))
    assert reuse.lookup("1", "Branch:Teller", "Patratu") is None


def test_known_ignores_the_refresh_slot_but_not_an_edit(tmp_path):
    _write(tmp_path, "2026_11_20", [_row("1")])
    reuse = _load(tmp_path, today=_due_day("1", dr.REFRESH_DAYS))
    assert reuse.known("1", "Branch:Teller", "Patratu") == TELLER
    assert reuse.known("1", "Branch:Head Teller", "Patratu") is None
    assert reuse.known("2", "Branch:Teller", "Patratu") is None


# ── the refresh slot counts days since the cache, not the day of the period ──

def test_weekly_runs_still_reach_every_posting_once_per_refresh_window():
    ids = [str(n) for n in range(200)]
    runs = [FOLDER_DAY + timedelta(days=7 * n) for n in range(dr.REFRESH_DAYS // 7 + 1)]
    due_runs = {job_id: 0 for job_id in ids}
    for since, today in zip(runs, runs[1:]):
        for job_id in ids:
            due_runs[job_id] += dr._due(job_id, dr.REFRESH_DAYS, today, since)
    assert set(due_runs.values()) == {1}


def test_nothing_is_due_on_the_cache_day_and_everything_after_a_full_period():
    assert not any(dr._due(str(n), dr.REFRESH_DAYS, FOLDER_DAY, FOLDER_DAY) for n in range(100))
    later = FOLDER_DAY + timedelta(days=dr.REFRESH_DAYS)
    assert all(dr._due(str(n), dr.REFRESH_DAYS, later, FOLDER_DAY) for n in range(100))


def test_a_weekly_run_re_reads_about_a_quarter_of_the_cache(tmp_path):
    _write(tmp_path, "2026_11_20", [_row(str(n), place="Ranchi") for n in range(400)])
    reuse = _load(tmp_path, today=FOLDER_DAY + timedelta(days=7))
    due = sum(reuse.lookup(str(n), "Branch:Teller", "Ranchi") is None for n in range(400))
    assert 70 <= due <= 130  # 7/28 of 400 = 100


# ── several runs back ────────────────────────────────────────────────────────

def test_lookback_keeps_text_an_unread_newer_run_could_not_get(tmp_path):
    _write(tmp_path, "2026_11_10", [_row("1"), _row("2")])
    _write(tmp_path, "2026_11_20", [
        _row("1", description=MISSING_JD_NOTE, description_source="fetch_failed"),
        _row("2", description=OFFICER),
    ])
    reuse = _load(tmp_path, today=FOLDER_DAY, lookback=3)
    assert reuse.known("1", "Branch:Teller", "Patratu") == TELLER   # older run's text survives
    assert reuse.known("2", "Branch:Teller", "Patratu") == OFFICER  # newest read wins
    assert _load(tmp_path, today=FOLDER_DAY).known("1", "Branch:Teller", "Patratu") is None


def test_an_unreadable_older_run_is_skipped_not_fatal(tmp_path):
    _write(tmp_path, "2026_11_10", [])
    (tmp_path / "Axis_Bank" / "Outputs" / "2026_11_10" / "jobs.json").write_text("{nope")
    _write(tmp_path, "2026_11_20", [_row("1")])
    assert _load(tmp_path, today=FOLDER_DAY, lookback=3).known("1", "Branch:Teller", "Patratu") == TELLER


def test_a_legacy_row_with_no_text_is_a_failed_read_not_an_empty_page(tmp_path):
    _write(tmp_path, "2026_11_20", [
        _row("1", description=MISSING_JD_NOTE),                          # written before stamping
        _row("2", description=MISSING_JD_NOTE, description_source="fetched"),  # page really empty
        _row("3"),
    ])
    reuse = _load(tmp_path, today=FOLDER_DAY, legacy_empty_is_unknown=True)
    assert reuse.lookup("1", "Branch:Teller", "Patratu") is None
    assert reuse.lookup("2", "Branch:Teller", "Patratu") == ("", CACHED)
    assert reuse.lookup("3", "Branch:Teller", "Patratu") == (TELLER, CACHED)


# ── describe(): one posting ──────────────────────────────────────────────────

def _reuse(cached=None, **kw):
    return DescriptionReuse(cached or {}, parser=PARSER, today=TODAY, **kw)


def _cached(**places):
    return {job_id: dr._Cached("branch:teller", place.lower(), TELLER) for job_id, place in places.items()}


def test_describe_reuses_a_known_posting_without_reading(monkeypatch):
    monkeypatch.setattr(dr, "_due", lambda *a: False)
    reuse = _reuse(_cached(a="Ranchi"))
    out = reuse.describe("a", "Branch:Teller", "Ranchi", lambda: pytest.fail("should not read"))
    assert out == (TELLER, CACHED)


def test_describe_reads_a_new_posting_once_and_records_it():
    reuse = _reuse()
    out = reuse.describe("n", "Branch:Teller", "Ranchi", lambda: dr.Read.text(OFFICER))
    assert out == (OFFICER, dr.FETCHED)
    assert reuse.counts[dr.FETCHED] == 1


def test_describe_keeps_known_text_when_the_read_fails(monkeypatch):
    monkeypatch.setattr(dr, "_due", lambda *a: True)
    reuse = _reuse(_cached(a="Ranchi"))
    assert reuse.describe("a", "Branch:Teller", "Ranchi", dr.Read.failed) == (TELLER, CACHED)
    assert reuse.describe("b", "Branch:Teller", "Ranchi", dr.Read.failed) == ("", dr.FETCH_FAILED)


def test_describe_never_returns_less_than_the_teaser():
    teaser = "A listing teaser that is longer than nothing at all, but not a full text."
    reuse = _reuse()
    assert reuse.describe("n", "T", "P", lambda: dr.Read.text(""), floor=teaser) == (teaser, dr.FETCHED)
    assert reuse.describe("m", "T", "P", dr.Read.failed, floor=teaser) == (teaser, dr.FETCH_FAILED)


# ── describe_all(): a whole listing ──────────────────────────────────────────

def _post(job_id, title, age=0, **kw):
    return dr.Posting(job_id, title, ref=job_id, age_days=age, **kw)


def test_blocked_read_stops_the_company_after_one_request():
    reuse = _reuse()
    calls = []

    def read(p):
        calls.append(p.job_id)
        return dr.Read.blocked("challenge")

    postings = [_post(str(n), f"Role {n % 3}") for n in range(30)]
    out = reuse.describe_all(postings, read)
    assert len(calls) == 1
    assert reuse.blocked and reuse.stopped_reason == "challenge"
    assert {d.source for d in out} == {dr.FETCH_FAILED}


def test_blocked_postings_keep_the_text_they_had(monkeypatch):
    monkeypatch.setattr(dr, "_due", lambda *a: True)
    reuse = _reuse(_cached(a="Ranchi", b="Ranchi"))
    out = reuse.describe_all(
        [dr.Posting("a", "Branch:Teller", "Ranchi"), dr.Posting("b", "Branch:Teller", "Ranchi"),
         dr.Posting("new", "Branch:Teller", "Ranchi")],
        lambda p: dr.Read.blocked("challenge"),
    )
    assert [d.source for d in out] == [dr.CACHED, dr.CACHED, dr.FETCH_FAILED]
    assert out[0].text == TELLER and out[2].text == ""


def test_one_posting_per_role_is_read_first_then_the_oldest_rest():
    reuse = _reuse()
    order = []
    postings = [
        _post("a1", "Alpha", age=1), _post("a2", "Alpha", age=9), _post("a3", "Alpha", age=5),
        _post("b1", "Beta", age=2),
        _post("c1", "Gamma", age=7), _post("c2", "Gamma", age=3),
    ]

    def read(p):
        order.append(p.job_id)
        return dr.Read.text(TELLER + p.job_id)

    reuse.describe_all(postings, read)
    # heads: biggest role first (Alpha's oldest), then Gamma's oldest, then Beta;
    # then everything left, oldest first
    assert order[:3] == ["a2", "c1", "b1"]
    assert order[3:] == ["a3", "c2", "a1"]


def test_every_role_has_a_text_when_reads_stop_early():
    reuse = _reuse()
    seen = []

    def read(p):
        seen.append(p.job_id)
        return dr.Read.text(TELLER) if len(seen) <= 3 else dr.Read.blocked("challenge")

    postings = [_post(f"{r}{n}", r) for r in ("Alpha", "Beta", "Gamma") for n in range(4)]
    out = reuse.describe_all(postings, read)
    described_roles = {p.title for p, d in zip(postings, out) if d.text}
    assert described_roles == {"Alpha", "Beta", "Gamma"}


def test_a_budget_never_goes_below_one_read_per_role():
    reuse = _reuse()
    reads = []

    def read(p):
        reads.append(p.job_id)
        return dr.Read.text(OFFICER + p.job_id)

    postings = [_post(f"{r}{n}", r) for r in ("Alpha", "Beta", "Gamma") for n in range(5)]
    out = reuse.describe_all(postings, read, budget=1)
    assert len(reads) == 3  # raised to the number of roles, no further
    assert reuse.counts["deferred"] == 12
    assert sum(d.source == dr.FETCH_FAILED for d in out) == 12


def test_new_postings_of_a_proven_shared_role_cost_one_read():
    cached = {f"old-{i}": dr._Cached("branch:teller", "mumbai", TELLER) for i in range(5)}
    reuse = _reuse(cached)
    reads = []

    def read(p):
        reads.append(p.job_id)
        return dr.Read.text(TELLER)

    out = reuse.describe_all([_post(f"new-{i}", "Branch:Teller", place="Ranchi") for i in range(6)], read)
    assert len(reads) == 1
    assert [d.source for d in out].count(SHARED) == 5


def test_a_posting_that_needs_its_own_page_is_never_filled_from_a_sibling():
    cached = {f"old-{i}": dr._Cached("branch:teller", "mumbai", TELLER) for i in range(5)}
    reuse = _reuse(cached)
    reads = []

    def read(p):
        reads.append(p.job_id)
        return dr.Read.text(TELLER)

    postings = [_post("new-1", "Branch:Teller"), _post("new-2", "Branch:Teller", must_read=True),
                _post("new-3", "Branch:Teller")]
    out = reuse.describe_all(postings, read)
    assert "new-2" in reads
    assert out[1].source == dr.FETCHED


def test_places_are_not_compared_when_the_listing_has_none_to_offer(monkeypatch):
    monkeypatch.setattr(dr, "_due", lambda *a: False)
    reuse = _reuse(_cached(a="Bengaluru"))
    assert reuse.lookup("a", "Branch:Teller", None) == (TELLER, CACHED)
    assert reuse.lookup("a", "Branch:Teller", "2 Locations") is None


# ── stopping on plain failures is opt-in ─────────────────────────────────────

def test_repeated_failures_stop_a_company_only_when_asked():
    postings = [_post(str(n), f"Role {n}") for n in range(12)]
    calls = []

    def read(p):
        calls.append(p.job_id)
        return dr.Read.failed()

    _reuse().describe_all(postings, read)
    assert len(calls) == 12
    calls.clear()
    stopping = _reuse(max_consecutive_failures=3)
    stopping.describe_all(postings, read)
    assert len(calls) == 3 and stopping.blocked


def test_a_success_resets_the_run_of_failures():
    reuse = _reuse(max_consecutive_failures=3)
    results = iter([dr.Read.failed(), dr.Read.failed(), dr.Read.text(TELLER), dr.Read.failed(), dr.Read.failed()])
    reuse.describe_all([_post(str(n), f"Role {n}") for n in range(5)], lambda p: next(results))
    assert not reuse.blocked
