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


def _not_due(job_id, period):
    """A date on which this posting is not in its rolling refresh slot."""
    day = TODAY
    while dr._due(job_id, period, day):
        day += timedelta(days=1)
    return day


def _due_day(job_id, period):
    day = TODAY
    while not dr._due(job_id, period, day):
        day += timedelta(days=1)
    return day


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
    day = TODAY
    while any(dr._due(j, dr.REFRESH_DAYS, day) for j in "123"):
        day += timedelta(days=1)
    reuse = _load(tmp_path, today=day)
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
