"""Workday reads each description once, politely, and never gives up what it knew.

From 2026-11-17 most Workday tenants answer the per-posting read with a
Cloudflare challenge (HTTP 429, `Cf-Mitigated: challenge`). Waiting cannot
clear one, so the first challenge stops that company's reads for the run and
every posting keeps the text a recent run had.
"""
from __future__ import annotations

import json
import pytest
from requests.structures import CaseInsensitiveDict

import providers.workday as wd
from providers import _description_reuse as dr
from utils import company_slug

COMPANY = "Acme Corp"
PORTAL = {"company": COMPANY, "tenant": "acme", "instance": "wd1", "career_site": "External"}
BODY = "Build and run production services for the company's customers. " * 6
OTHER = "Analyse data and present findings to the leadership team weekly. " * 6


class Resp:
    def __init__(self, status=200, jd=BODY, headers=None, location="Bengaluru, India"):
        self.status_code = status
        self.headers = CaseInsensitiveDict(headers or {})
        self._jd = jd
        self._location = location

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return {"jobPostingInfo": {"jobDescription": self._jd, "location": self._location,
                                   "additionalLocations": [{"descriptor": "Pune, India"}]}}


CHALLENGE = lambda: Resp(429, headers={"Cf-Mitigated": "challenge", "Content-Type": "text/html"})  # noqa: E731


def _jobs(n, roles=None, place="Bengaluru"):
    roles = roles or n
    return [{"job_id": f"R{i}", "title": f"Engineer {i % roles}", "_ext": f"/job/{place}/E_R{i}",
             "raw_jd_text": "", "location_city": place, "date_posted": "Posted 3 Days Ago",
             "job_url": f"https://acme/job/{i}"} for i in range(n)]


@pytest.fixture
def web(monkeypatch):
    """Record every detail GET; answer from `answers` (a list, then the last one repeats)."""
    state = {"urls": [], "answers": [lambda: Resp()], "sleeps": []}

    def get(url, **kw):
        state["urls"].append(url)
        idx = min(len(state["urls"]) - 1, len(state["answers"]) - 1)
        return state["answers"][idx]()

    monkeypatch.setattr(wd.requests, "get", get)
    monkeypatch.setattr(wd.time, "sleep", lambda s: state["sleeps"].append(s))
    monkeypatch.setattr(wd.fc, "batch_scrape", lambda urls: pytest.fail("Firecrawl must not be tried"))
    return state


def _cache(tmp_path, monkeypatch, rows, folder="2026_10_01"):
    path = tmp_path / company_slug(COMPANY) / "Outputs" / folder
    path.mkdir(parents=True)
    (path / "jobs.json").write_text(json.dumps(rows))
    (path / "jobs.complete").write_text("{}")
    monkeypatch.setattr("config.DESCRIPTION_REUSE", True)
    monkeypatch.setattr("config.OUTPUT_BASE", str(tmp_path))


def _row(job_id, title, description=BODY, place="Bengaluru, India", **extra):
    return {"job_id": job_id, "job_title": title, "job_description": description, "location_raw": place,
            "locations": [place, "Pune, India"], "source_platform": "Workday", **extra}


# ── a challenge costs three requests, not one per posting ────────────────────

def test_three_challenges_in_a_row_stop_the_company(web):
    web["answers"] = [CHALLENGE]
    jobs = _jobs(40)
    wd._fetch_workday_jds(jobs, PORTAL, limit=40)
    assert len(web["urls"]) == 3
    assert {j["description_source"] for j in jobs} == {"fetch_failed"}
    assert all(j["raw_jd_text"] == "" for j in jobs)


def test_a_challenge_is_not_retried_or_waited_out(web):
    web["answers"] = [CHALLENGE]
    wd._fetch_workday_jds(_jobs(1), PORTAL, limit=1)
    assert len(web["urls"]) == 1 and web["sleeps"] == []


def test_a_tenant_that_challenges_only_some_requests_keeps_being_read(web):
    # Deutsche Bank 2026-12-12: 4 of 12 reads answered, the rest were challenged.
    pattern = [CHALLENGE, CHALLENGE, Resp, CHALLENGE, Resp, CHALLENGE, CHALLENGE, Resp]
    web["answers"] = pattern + [Resp]
    jobs = _jobs(12)
    wd._fetch_workday_jds(jobs, PORTAL, limit=12)
    assert len(web["urls"]) == 12  # never three in a row, so every posting was tried
    assert sum(j["description_source"] == "fetched" for j in jobs) == 7


def test_an_html_refusal_without_the_header_is_a_challenge_too(web):
    web["answers"] = [lambda: Resp(403, headers={"Content-Type": "text/html; charset=UTF-8"})]
    wd._fetch_workday_jds(_jobs(10), PORTAL, limit=10)
    assert len(web["urls"]) == 3 and web["sleeps"] == []


def test_a_challenge_never_falls_back_to_a_browser_scrape(web):
    web["answers"] = [CHALLENGE]  # the fixture fails the test if Firecrawl is called
    wd._fetch_workday_jds(_jobs(5), PORTAL, limit=5)


# ── a plain rate limit is waited out, then stops the company ─────────────────

def test_a_429_is_retried_after_the_wait_then_read(web):
    web["answers"] = [lambda: Resp(429, headers={"Retry-After": "7", "Content-Type": "application/json"}), Resp]
    jobs = _jobs(1)
    wd._fetch_workday_jds(jobs, PORTAL, limit=1)
    assert len(web["urls"]) == 2
    assert web["sleeps"] == [7.0]
    assert jobs[0]["raw_jd_text"].startswith("Build and run") and jobs[0]["description_source"] == "fetched"


def test_a_429_that_outlasts_the_waits_stops_the_company(web):
    web["answers"] = [lambda: Resp(429, headers={"Content-Type": "application/json"})]
    jobs = _jobs(30)
    wd._fetch_workday_jds(jobs, PORTAL, limit=30)
    assert len(web["urls"]) == 3  # one posting, three tries; the other 29 are not asked
    assert {j["description_source"] for j in jobs} == {"fetch_failed"}


def test_repeated_plain_failures_stop_the_company(web, monkeypatch):
    monkeypatch.setattr("config.WORKDAY_JD_MAX_FAILURES", 4)  # the default is 3
    web["answers"] = [lambda: Resp(500, headers={"Content-Type": "application/json"})]
    wd._fetch_workday_jds(_jobs(30), PORTAL, limit=30)
    assert len(web["urls"]) == 4


# ── reuse ────────────────────────────────────────────────────────────────────

def test_a_known_posting_is_not_read_and_keeps_its_detail_location(web, tmp_path, monkeypatch):
    _cache(tmp_path, monkeypatch, [_row("R0", "Engineer 0"), _row("R1", "Engineer 1")])
    jobs = _jobs(2, place="2 Locations")  # the listing only says how many
    monkeypatch.setattr(dr, "_due", lambda *a: False)
    wd._fetch_workday_jds(jobs, PORTAL, limit=2)
    assert web["urls"] == []
    assert [j["description_source"] for j in jobs] == ["cached", "cached"]
    assert jobs[0]["raw_jd_text"].startswith("Build and run")
    assert jobs[0]["location_city"] == "Bengaluru, India" and jobs[0]["locations"] == ["Bengaluru, India", "Pune, India"]
    assert all(j["description_parser"] == wd.WORKDAY_DESCRIPTION_PARSER for j in jobs)


def test_a_new_posting_is_read_and_takes_its_locations_from_the_detail_page(web):
    jobs = _jobs(1, place="2 Locations")
    wd._fetch_workday_jds(jobs, PORTAL, limit=1)
    assert jobs[0]["location_city"] == "Bengaluru, India"
    assert jobs[0]["locations"] == ["Bengaluru, India", "Pune, India"]


def test_a_challenged_run_keeps_the_text_every_known_posting_had(web, tmp_path, monkeypatch):
    # The cache is old enough that every posting is due a re-read.
    _cache(tmp_path, monkeypatch, [_row(f"R{i}", f"Engineer {i}") for i in range(6)])
    web["answers"] = [CHALLENGE]
    jobs = _jobs(8)  # R0..R5 known, R6 and R7 new
    wd._fetch_workday_jds(jobs, PORTAL, limit=8)
    assert len(web["urls"]) == 3
    assert [j["description_source"] for j in jobs] == ["cached"] * 6 + ["fetch_failed"] * 2
    assert all(j["raw_jd_text"] for j in jobs[:6]) and not any(j["raw_jd_text"] for j in jobs[6:])


def test_an_old_row_with_no_text_is_read_again_not_trusted_as_an_empty_page(web, tmp_path, monkeypatch):
    legacy_empty = _row("R0", "Engineer 0", description="No JD provided on the company page. Matching and skill "
                        "extraction are unavailable for this role until a job description is published.")
    _cache(tmp_path, monkeypatch, [legacy_empty])
    monkeypatch.setattr(dr, "_due", lambda *a: False)
    jobs = _jobs(1)
    wd._fetch_workday_jds(jobs, PORTAL, limit=1)
    assert len(web["urls"]) == 1 and jobs[0]["description_source"] == "fetched"


def test_a_role_proven_to_share_one_text_costs_one_read(web, tmp_path, monkeypatch):
    _cache(tmp_path, monkeypatch, [_row(f"old{i}", "Branch Teller") for i in range(5)])
    jobs = [{**j, "title": "Branch Teller"} for j in _jobs(6)]
    wd._fetch_workday_jds(jobs, PORTAL, limit=6)
    assert len(web["urls"]) == 1
    assert [j["description_source"] for j in jobs].count("shared") == 5


def test_a_multi_location_posting_always_reads_its_own_page(web, tmp_path, monkeypatch):
    _cache(tmp_path, monkeypatch, [_row(f"old{i}", "Branch Teller") for i in range(5)])
    jobs = [{**j, "title": "Branch Teller"} for j in _jobs(3)]
    jobs[2]["location_city"] = "3 Locations"
    wd._fetch_workday_jds(jobs, PORTAL, limit=3)
    assert len(web["urls"]) == 2  # the first (proves the role) and the multi-location one
    assert jobs[2]["description_source"] == "fetched"


# ── what is read first ───────────────────────────────────────────────────────

def test_one_posting_per_role_is_read_before_any_second_one(web):
    jobs = _jobs(9, roles=3)  # three roles of three
    for j in jobs:
        j["date_posted"] = f"Posted {int(j['job_id'][1:]) + 1} Days Ago"
    wd._fetch_workday_jds(jobs, PORTAL, limit=9)
    first_three = {u.rsplit("_", 1)[1] for u in web["urls"][:3]}
    roles_first = {jobs[int(r[1:])]["title"] for r in first_three}
    assert len(roles_first) == 3


# ── listing helpers ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,days", [
    ("Posted Today", 0), ("Posted Yesterday", 1), ("Posted 3 Days Ago", 3),
    ("Posted 30+ Days Ago", 30), (None, 0), ("", 0),
])
def test_posting_age_from_the_listing(text, days):
    assert wd._posted_days_ago(text) == days


@pytest.mark.parametrize("text,needs", [
    ("2 Locations", True), ("12 locations", True), ("", True), (None, True),
    ("Bengaluru", False), ("Gurgaon, India", False),
])
def test_only_a_multi_location_listing_needs_its_own_page(text, needs):
    assert wd._needs_detail_location(text) is needs
