"""Role cards publish one `jobs` row per role and every posting to job_postings."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import csv_importer
import job_postings
import trusted_job_lifecycle as lifecycle
from role_card import CARD_ID_PREFIX, card_job_id, fold_into_role_cards, role_card_key

TELLER = "Serve customers at the branch counter and handle cash. " * 4
OFFICER = "Grow relationships with branch customers across products. " * 4
NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


def _posting(job_id, title="Branch:Teller", place="Patratu", text=TELLER):
    return {
        "job_id": job_id,
        "job_title": title,
        "job_description": text,
        "company_name": "Axis Bank",
        "location": place,
        "location_raw": place,
        "apply_url": f"https://axisbank.ripplehire.com/candidate/candidatejobdetail?jobSeq={job_id}",
        "career_band": "business_ops",
        "career_band_source": "deterministic_title_or_role_domain",
        "career_band_source_hash": "h-" + title,
        "role_card_key": role_card_key(title, text, place),
    }


# ── fold ─────────────────────────────────────────────────────────────────────

def test_postings_with_one_text_become_one_card_and_keep_every_posting():
    rows = [_posting("1"), _posting("2", place="Ranchi"), _posting("3", place="Ranchi"), _posting("4", text=OFFICER)]
    cards = fold_into_role_cards(rows)
    assert [c["open_postings"] for c in cards] == [3, 1]
    teller = cards[0]
    assert teller["job_id"].startswith(CARD_ID_PREFIX)
    assert teller["locations"] == ["Ranchi", "Patratu"]  # most postings first
    assert teller["location"] == "Ranchi"
    assert [p["posting_id"] for p in teller["_postings"]] == ["1", "2", "3"]
    assert teller["_postings"][1]["apply_url"].endswith("jobSeq=2")


def test_card_ids_are_stable_across_runs_and_postings():
    first = fold_into_role_cards([_posting("1"), _posting("2")])
    later = fold_into_role_cards([_posting("9", place="Pune")])
    assert first[0]["job_id"] == later[0]["job_id"] == card_job_id("Axis Bank", role_card_key("x", TELLER, ""))


def test_the_card_shows_the_most_common_title_with_its_own_provenance():
    rows = [
        _posting("1", title="Premier Acquisition Manager_Mumbai"),
        _posting("2", title="Premier Acquisition Manager"),
        _posting("3", title="Premier Acquisition Manager"),
    ]
    card = fold_into_role_cards(rows)[0]
    assert card["job_title"] == "Premier Acquisition Manager"
    # Title and text come from one posting, so the band's source hash still holds.
    assert card["career_band_source_hash"] == "h-Premier Acquisition Manager"


def test_postings_without_a_stamped_key_are_keyed_on_the_fly():
    legacy = {k: v for k, v in _posting("1").items() if k != "role_card_key"}
    assert fold_into_role_cards([legacy, _posting("2")])[0]["open_postings"] == 2


# ── importer ─────────────────────────────────────────────────────────────────

def test_import_folds_only_role_card_companies(monkeypatch, tmp_path):
    folder = tmp_path / "Axis_Bank" / "Outputs" / "2026_11_30"
    folder.mkdir(parents=True)
    path = folder / "jobs.json"
    path.write_text(json.dumps([_posting("1"), _posting("2", place="Ranchi")]))

    def run():
        return csv_importer.import_file(None, path, {}, None, None, dry_run=True, source_only=True)

    monkeypatch.setattr("config.ROLE_CARD_COMPANIES", frozenset())
    plain = run()
    assert plain["job_ids"] == {"1": "1", "2": "2"} and plain["role_cards"] is None

    monkeypatch.setattr("config.ROLE_CARD_COMPANIES", frozenset({"Axis Bank"}))
    carded = run()
    assert len(carded["job_ids"]) == 1 and next(iter(carded["job_ids"])).startswith(CARD_ID_PREFIX)
    postings = carded["role_cards"][0]["_postings"]
    assert [(p["posting_id"], p["location_city"]) for p in postings] == [("1", "Patratu"), ("2", "Ranchi")]


def test_a_card_row_carries_its_open_postings(monkeypatch):
    written = []
    monkeypatch.setattr(csv_importer, "_namespace_cross_company_collisions", lambda sb, jobs: 0)
    monkeypatch.setattr(csv_importer, "_fetch_existing_summaries", lambda sb, ids: {})
    monkeypatch.setattr(csv_importer, "ingest_jobs", lambda sb, rows: written.extend(rows) or {})
    card = fold_into_role_cards([_posting("1"), _posting("2")])[0]
    csv_importer._upsert_jobs(None, [card, _posting("3", text=OFFICER)], 20261130, __import__("collections").Counter(), source_only=True)
    by_id = {r["job_id"]: r for r in written}
    assert by_id[card["job_id"]]["open_postings"] == 2
    assert "open_postings" not in by_id["3"]  # ordinary listings never send the key
    assert "_postings" not in by_id[card["job_id"]]


# ── lifecycle ────────────────────────────────────────────────────────────────

def test_coverage_counts_postings_so_switching_to_cards_is_not_a_broken_run():
    cards = fold_into_role_cards([_posting(str(i)) for i in range(90)] + [_posting("x", text=OFFICER)])
    observed = lifecycle.observed_postings(cards)
    assert (len(cards), observed) == (2, 91)
    # 91 postings against a last complete run of 100 listings: complete, so
    # the old per-posting rows close in favour of the cards.
    assert lifecycle.assess_source_run(current_count=observed, prior_good_count=100).status == "complete"


def _lifecycle(monkeypatch, *, prior_good, calls):
    monkeypatch.setattr(lifecycle, "_resolve_company", lambda sb, company: "company-1")
    monkeypatch.setattr(lifecycle, "_fetch_company_jobs", lambda sb, company_id: [])
    monkeypatch.setattr(lifecycle, "_prior_good_count", lambda sb, company_id: prior_good)
    monkeypatch.setattr(
        lifecycle, "_write_source_run",
        lambda *a, **kw: calls.append(("source_run", kw["current_count"])) or "source-run-1",
    )
    monkeypatch.setattr(lifecycle, "_apply_seen", lambda *a, **kw: calls.append("seen"))
    monkeypatch.setattr(lifecycle, "_apply_missing", lambda *a, **kw: calls.append("missing"))
    monkeypatch.setattr(
        lifecycle, "sync_company_postings",
        lambda sb, **kw: calls.append(("postings", len(kw["cards"]), kw["complete"])),
    )


def _run(cards):
    return lifecycle.sync_company_run(
        object(), feed_run_id="feed-1", company="Axis Bank", jobs=cards,
        skill_id_map={}, quality_status="ok", dry_run=False, write_skill_facts=False,
    )


def test_a_complete_card_run_records_postings_and_closes_missing_ones(monkeypatch):
    calls = []
    _lifecycle(monkeypatch, prior_good=100, calls=calls)
    cards = fold_into_role_cards([_posting(str(i)) for i in range(95)])
    assert _run(cards).status == "complete"
    assert calls == [("source_run", 95), "seen", "missing", ("postings", 1, True)]


def test_a_partial_card_run_closes_no_posting(monkeypatch):
    calls = []
    _lifecycle(monkeypatch, prior_good=100, calls=calls)
    cards = fold_into_role_cards([_posting(str(i)) for i in range(30)])
    assert _run(cards).status == "partial"
    assert calls == [("source_run", 30), "seen", ("postings", 1, False)]


def test_the_lifecycle_uses_the_published_cards_not_the_file_postings(monkeypatch, tmp_path):
    folder = tmp_path / "Axis_Bank" / "Outputs" / "2026_11_30"
    folder.mkdir(parents=True)
    path = folder / "jobs.json"
    path.write_text(json.dumps([_posting("1"), _posting("2")]))
    cards = fold_into_role_cards([_posting("1"), _posting("2")])
    seen = []
    monkeypatch.setattr(
        lifecycle, "sync_company_run",
        lambda sb, **kw: seen.extend(j["job_id"] for j in kw["jobs"]) or lifecycle.SourceRunAssessment("complete", None),
    )
    lifecycle.sync_import_run(
        object(), feed_run_id="feed-1", json_files=[path], skill_id_map={},
        eligible_companies={"Axis Bank"}, quality_status="ok", dry_run=True,
        eligible_job_ids={"Axis Bank": {cards[0]["job_id"]: cards[0]["job_id"]}},
        role_cards={"Axis Bank": cards},
    )
    assert seen == [cards[0]["job_id"]]


# ── job_postings writes ──────────────────────────────────────────────────────

class _Query:
    def __init__(self, sb, table):
        self.sb, self.table, self.filters = sb, table, []

    def upsert(self, rows, **kw):
        self.sb.upserts.extend(rows)
        return self

    def update(self, payload):
        self.payload = payload
        return self

    def select(self, *_):
        return self

    def eq(self, col, val):
        self.filters.append((col, val))
        return self

    def is_(self, *_):
        return self

    def in_(self, col, values):
        self.sb.closed.extend(values)
        return self

    def gt(self, *_):
        return self

    def order(self, *_ , **__):
        return self

    def limit(self, *_):
        return self

    def execute(self):
        class _R:
            data = self.sb.open_rows
        return _R()


class _Sb:
    def __init__(self, open_ids):
        self.upserts, self.closed = [], []
        self.open_rows = [{"posting_id": i} for i in open_ids]

    def table(self, name):
        assert name == "job_postings"
        return _Query(self, name)


def test_sync_writes_seen_postings_open_and_closes_the_rest():
    sb = _Sb(open_ids=["1", "2", "gone"])
    cards = fold_into_role_cards([_posting("1"), _posting("2"), _posting("new")])
    result = job_postings.sync_company_postings(
        sb, company="Axis Bank", cards=cards, source_run_id="run-1", complete=True, now=NOW,
    )
    assert result == {"open": 3, "closed": 1}
    assert sb.closed == ["gone"]
    row = sb.upserts[0]
    assert row["card_job_id"] == cards[0]["job_id"] and row["closed_at"] is None
    assert row["apply_url"].endswith("jobSeq=1")


def test_sync_after_a_partial_run_closes_nothing():
    sb = _Sb(open_ids=["gone"])
    cards = fold_into_role_cards([_posting("1")])
    assert job_postings.sync_company_postings(
        sb, company="Axis Bank", cards=cards, source_run_id="run-1", complete=False, now=NOW,
    ) == {"open": 1, "closed": 0}
    assert sb.closed == []
