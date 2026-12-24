"""Accenture lists 33,296 India jobs and Workday shows 2,000 of them. About 9,100
live jobs were due to hide in the last week of 2026 because nobody could see them
on the list. Reading the list in parts confirms them, and nothing else.
"""

import pytest
import requests

import providers.workday as wd
import trusted_job_lifecycle as lifecycle
from providers import _workday_slices as slices
from providers._workday_slices import read_in_slices
from writer import save_jobs

PAGE = 20


class Board:
    """A Workday board: filters with true counts, and no list past the ceiling."""

    def __init__(self, jobs, *, ceiling=100, fails_after=None):
        self.jobs, self.ceiling, self.fails_after = jobs, ceiling, fails_after
        self.asked = 0

    def __call__(self, facets, offset):
        self.asked += 1
        if self.fails_after is not None and self.asked > self.fails_after:
            raise requests.ConnectionError("dropped")
        held = [job for job in self.jobs if all(set(ids) & set(job[param]) for param, ids in facets.items())]
        start = min(offset, self.ceiling - PAGE)
        counts = {
            param: {value: sum(value in job[param] for job in held) for job in held for value in job[param]}
            for param in ("country", "family", "city", "skill")
        }

        def facet(param):
            return {"facetParameter": param, "values": [{"id": v, "count": n} for v, n in counts[param].items()]}

        return {
            "total": min(len(held), self.ceiling),
            "jobPostings": [
                {"title": "Analyst", "externalPath": f"/job/Pune/A_{job['id']}", "bulletFields": [job["id"]]}
                for job in held[start:start + PAGE]
            ],
            "facets": [
                facet("family"), facet("skill"),
                {"facetParameter": "places", "values": [facet("country"), facet("city")]},
                {"facetParameter": "distance", "values": [{"id": "ten-miles", "count": 1}]},
            ],
        }


def _jobs(count, family, *, cities=("Pune",), skills=("Java",), start=0):
    return [
        {"id": f"{family}-{n}", "country": ["IN"], "family": [family],
         "city": [cities[n % len(cities)]], "skill": [skills[n % len(skills)]]}
        for n in range(start, start + count)
    ]


@pytest.fixture(autouse=True)
def small_ceiling(monkeypatch):
    monkeypatch.setattr(slices, "CEILING", 100)


def _read(board, max_pages=1000):
    return read_in_slices(
        board, {"country": ["IN"]}, page_size=PAGE, max_pages=max_pages,
        read_id=lambda posting: posting["bulletFields"][0],
    )


def test_every_job_is_seen_through_parts_that_fit():
    jobs = _jobs(90, "Consulting") + _jobs(70, "Strategy") + _jobs(3, "Legal")

    read = _read(Board(jobs))

    assert read.ids == {job["id"] for job in jobs}
    assert (read.size, read.stopped) == (163, None)


def test_a_part_still_too_long_is_split_again():
    cities, skills = ("Pune", "Chennai"), ("Java", "Test", "Data", "Cloud", "Ops")
    jobs = _jobs(300, "Software", cities=cities, skills=skills) + _jobs(40, "Legal")

    assert _read(Board(jobs)).ids == {job["id"] for job in jobs}


def test_a_filter_that_counts_jobs_twice_is_not_the_first_choice():
    """Cities add up to more than the list: a job in three is read three times."""
    jobs = _jobs(80, "Consulting") + _jobs(80, "Strategy")
    for job in jobs:
        job["city"] = ["Pune", "Chennai", "Mumbai"]
        job["city"] = job["city"][: 2 if job["id"].endswith("1") else 3]
    board = Board(jobs)

    assert len(_read(board).ids) == 160
    assert board.asked <= 2 + 2 * 5


def test_a_part_nothing_can_split_is_read_as_far_as_it_goes():
    jobs = _jobs(150, "Software") + _jobs(10, "Legal")

    read = _read(Board(jobs))

    assert len(read.ids) == 110 and read.size == 160


def test_a_board_that_refuses_part_way_keeps_what_was_read():
    jobs = _jobs(90, "Consulting") + _jobs(70, "Strategy") + _jobs(3, "Legal")

    read = _read(Board(jobs, fails_after=5))

    assert 0 < len(read.ids) < 163
    assert "dropped" in read.stopped


def test_the_page_limit_ends_the_reading():
    read = _read(Board(_jobs(90, "Consulting") + _jobs(70, "Strategy")), max_pages=4)

    assert read.pages == 4 and "4 pages" in read.stopped


# ── The Workday reader ───────────────────────────────────────────────────────

PORTAL = {
    "company": "Accenture", "tenant": "accenture", "instance": "wd103", "career_site": "AccentureCareers",
    "endpoint": "https://accenture.wd103.myworkdayjobs.com/wday/cxs/accenture/AccentureCareers/jobs",
    "workday_facet_param": "country", "workday_india_uuids": ["IN"],
}


class _Resp:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def _scrape(monkeypatch, jobs, **kwargs):
    board = Board(jobs)
    monkeypatch.setattr(wd.requests, "post", lambda url, json=None, **_: _Resp(board(json["appliedFacets"], json["offset"])))
    monkeypatch.setattr(wd, "_fetch_workday_jds", lambda jobs, portal, limit=None: None)
    monkeypatch.setattr(wd.time, "sleep", lambda _seconds: None)
    return wd.WorkdayProvider().scrape(PORTAL, **kwargs)


def test_a_list_past_the_ceiling_names_every_job_on_it(monkeypatch):
    jobs = _jobs(90, "Consulting") + _jobs(70, "Strategy")

    result = _scrape(monkeypatch, jobs)

    read = {job["job_id"] for job in result.jobs}
    assert len(read) == 100
    assert result.also_listed == {job["id"] for job in jobs}
    assert all(job["listing_truncated"] for job in result.jobs)


def test_a_job_the_cap_drops_is_still_listed(monkeypatch):
    jobs = _jobs(90, "Consulting") + _jobs(70, "Strategy")

    result = _scrape(monkeypatch, jobs, max_jobs=30)

    assert len(result.jobs) <= 30
    assert len(result.also_listed) == 160


def test_a_list_that_fits_is_not_read_twice(monkeypatch):
    assert _scrape(monkeypatch, _jobs(50, "Consulting")).also_listed == frozenset()


def test_a_validation_run_does_not_read_the_rest(monkeypatch):
    jobs = _jobs(90, "Consulting") + _jobs(70, "Strategy")

    assert _scrape(monkeypatch, jobs, validate_mode=True).also_listed == frozenset()


# ── From the run to Myro ─────────────────────────────────────────────────────


def _save(tmp_path, also_listed):
    row = {"job_id": "read", "company_name": "Accenture", "job_title": "Analyst", "listing_truncated": True}
    path, _ = save_jobs("Accenture", [row], output_base=str(tmp_path), run_date="2026_12_24", also_listed=also_listed)
    return lifecycle.Path(path)


def _publish(monkeypatch, path, existing):
    told = {}
    monkeypatch.setattr(lifecycle.listing_evidence, "send", lambda _sb, kind, ids, **_: told.setdefault(kind, set(ids)))
    monkeypatch.setattr(lifecycle, "_tag_company", lambda *_: None)
    monkeypatch.setattr(lifecycle, "_resolve_company", lambda sb, company: "c1")
    monkeypatch.setattr(lifecycle, "_fetch_company_jobs", lambda sb, company_id: existing)
    monkeypatch.setattr(lifecycle, "_prior_good_count", lambda *_: 1)
    monkeypatch.setattr(lifecycle, "_write_source_run", lambda sb, **_: "run-1")
    lifecycle.sync_import_run(
        object(), feed_run_id="f1", json_files=[path], skill_id_map={}, eligible_companies={"Accenture"},
        quality_status="ok", dry_run=False, write_skill_facts=False,
    )
    return told


def test_only_jobs_myro_shows_or_hides_are_confirmed(tmp_path, monkeypatch):
    """No new job, none brought back from closed, and nothing closed."""
    existing = [
        {"job_id": "shown", "is_active": True, "listing_confidence": "active"},
        {"job_id": "hidden", "is_active": True, "listing_confidence": "uncertain"},
        {"job_id": "closed", "is_active": False, "listing_confidence": "closed"},
        {"job_id": "not-on-the-list", "is_active": True, "listing_confidence": "active"},
    ]
    path = _save(tmp_path, {"shown", "hidden", "closed", "unknown-to-myro"})

    assert _publish(monkeypatch, path, existing) == {"listed": {"read", "shown", "hidden"}}


def test_a_later_run_does_not_vouch_for_an_earlier_ones_ids(tmp_path, monkeypatch):
    _save(tmp_path, {"shown"})
    path = _save(tmp_path, ())

    told = _publish(monkeypatch, path, [{"job_id": "shown", "is_active": True, "listing_confidence": "active"}])

    assert told == {"listed": {"read"}}
