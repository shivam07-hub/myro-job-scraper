"""One title, many jobs: what the job's own text says tells them apart (#82)."""
import pytest

import csv_importer
from role_detail import stated_role_detail

_JAVA = """Project Role : Custom Software Engineer
Must have skills : Java Full Stack Development
Good to have skills : AWS Administration
Minimum 5 year(s) of experience is required"""


@pytest.mark.parametrize(("text", "detail"), [
    (_JAVA, "Java Full Stack Development · 5"),
    ("Must have skills : SAP ABAP Good to have skills : NA Minimum 7.5 year(s) of experience is required", "SAP ABAP · 7.5"),
    ("Skill required: Record To Report - Account Reconciliations Designation: Ops Analyst Years of Experience: 3 to 5 years",
     "Record To Report - Account Reconciliations · 3"),
    ("Must have skills : Python Minimum of a good attitude", "Python"),
])
def test_the_skill_and_the_least_years_are_read(text, detail) -> None:
    assert stated_role_detail(text) == detail


@pytest.mark.parametrize("text", [
    None, "", "No JD provided on the company page.",
    "You must have skills in Java and five years of experience.",
    "Minimum 5 years of experience in sales.",
])
def test_a_job_that_states_no_skill_line_has_none(text) -> None:
    assert stated_role_detail(text) is None


def test_every_published_row_says_it_or_says_there_is_none(monkeypatch) -> None:
    """Sent as null too: a job whose text dropped the line must lose the old one."""
    sent = []
    monkeypatch.setattr(csv_importer, "_fetch_existing_summaries", lambda *_: {})
    monkeypatch.setattr(csv_importer, "hold_known_descriptions", lambda _sb, rows: (rows, 0))
    monkeypatch.setattr(csv_importer, "ingest_jobs", lambda _sb, rows, listed_at=None: sent.extend(rows) or csv_importer.Counter())
    job = {"company_name": "Accenture", "job_title": "Custom Software Engineer", "location": "Pune"}

    csv_importer._upsert_jobs(object(), [
        {**job, "job_id": "1", "job_description": _JAVA}, {**job, "job_id": "2", "job_description": "Plain text."},
    ], 20261224, csv_importer.Counter(), source_only=True)

    assert {row["job_id"]: row["role_detail"] for row in sent} == {"1": "Java Full Stack Development · 5", "2": None}
