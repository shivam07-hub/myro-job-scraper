"""Kula boards stream their jobs, and each description once, in Next.js chunks."""
from __future__ import annotations

import json

import pytest
import requests

import providers.kula as kula
from providers.base import ScrapeReason

PORTAL = {"company": "Example", "endpoint": "https://careers.kula.ai/example", "india_only": True}
PUNE = {"location": "Pune, Maharashtra, India", "country_code": "IN"}
BENGALURU = {"location": "Bengaluru, Karnataka, India", "country_code": "IN"}
SINGAPORE = {"location": "Singapore", "country_code": "SG"}


def _item(n: int, *offices: dict, text: str = "$1d", **extra) -> dict:
    return {
        "id": n, "title": f"Engineer {n} ", "listed": True, "on_career_page": True, "kind": "external",
        "launch_at": "2026-12-09T06:15:55.000Z",
        "ats_job": {"job_description": text, "ats_department": {"name": "Tech"}, "offices": list(offices)}, **extra,
    }


def _page(items: list[dict] | None, texts: dict[str, str] | None = None) -> str:
    stream = '0:["$","div",null,{}]\n'
    for row, text in (texts or {}).items():
        stream += f"{row}:T{len(text.encode()):x},{text}"   # the next row follows with no newline
    if items is not None:
        stream += f'2:["$","$L1c",null,{{"jobs":{json.dumps(items)}}}]\n'
    cut = len(stream) // 2
    links = "".join(f'<a href="/example/{i["id"]}-engineer">x</a>' for i in items or [])
    chunks = "".join(f"<script>self.__next_f.push([1,{json.dumps(part)}])</script>" for part in (stream[:cut], stream[cut:]))
    return links + chunks


def _scrape(monkeypatch, html: str, status: int = 200):
    response = requests.Response()
    response.status_code = status
    response._content = html.encode()
    response.encoding = "utf-8"
    monkeypatch.setattr(kula.requests, "get", lambda *a, **k: response)
    return kula.KulaProvider().scrape(PORTAL)


def test_descriptions_are_matched_by_reference(monkeypatch) -> None:
    texts = {"1d": "<p>Builds Domino’s campaigns\n2:not a row</p>", "1e": "<p>Runs payroll</p>"}
    jobs = _scrape(monkeypatch, _page([_item(1, PUNE), _item(2, BENGALURU, text="$1e")], texts)).jobs
    assert [j["raw_jd_text"] for j in jobs] == ["Builds Domino’s campaigns 2:not a row", "Runs payroll"]
    assert jobs[0]["job_url"] == "https://careers.kula.ai/example/1-engineer"
    assert (jobs[0]["title"], jobs[0]["date_posted"]) == ("Engineer 1", "2026-12-09")


def test_only_public_india_jobs_are_kept(monkeypatch) -> None:
    items = [
        _item(1, SINGAPORE, PUNE, BENGALURU, text="Inline"), _item(2, SINGAPORE),
        _item(3, PUNE, kind="internal"), _item(4, PUNE, listed=False), _item(5, PUNE, on_career_page=False),
    ]
    [job] = _scrape(monkeypatch, _page(items)).jobs
    assert job["job_id"] == "1"
    assert job["locations"] == ["Pune, Maharashtra, India", "Bengaluru, Karnataka, India"]


@pytest.mark.parametrize("html, status, reason", [
    (_page([]), 200, ScrapeReason.NO_JOBS),
    (_page(None), 200, ScrapeReason.API_BLOCKED),   # layout changed, not an empty board
    ("", 403, ScrapeReason.API_BLOCKED),
])
def test_an_unreadable_page_is_not_an_empty_board(monkeypatch, html, status, reason) -> None:
    assert _scrape(monkeypatch, html, status).reason is reason
