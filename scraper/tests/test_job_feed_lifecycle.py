from datetime import datetime, timezone

from schema import MISSING_JD_NOTE
from job_summary import extractive_job_summary
from trusted_job_lifecycle import AGE_STALE_DAYS, stale_last_seen_cutoff
from writer import to_canonical


def test_extractive_summary_uses_jd_sentences() -> None:
    summary = extractive_job_summary(
        "Data Engineer",
        "Build reliable data platforms using Python and SQL. Own Airflow DAGs for daily loads. Apply now on the careers site.",
    )
    assert "Python" in summary
    assert "Apply now" not in summary
    assert len(summary.split()) <= 60


def test_extractive_summary_for_missing_jd() -> None:
    assert extractive_job_summary("Guard", "", metadata_only=True) == MISSING_JD_NOTE


def test_to_canonical_always_has_a_summary() -> None:
    row = to_canonical(
        {
            "job_id": "req-1",
            "title": "Senior Engineer",
            "raw_jd_text": "Build reliable data systems and maintain production pipelines with the platform team.",
            "industry": "Technology",
            "job_url": "https://example.com/jobs/req-1",
            "location_city": "Bengaluru, India",
        },
        "Example Co",
    )
    assert row["job_summary"]
    assert row["job_summary"] != MISSING_JD_NOTE


def test_age_cutoff_is_thirty_days() -> None:
    assert AGE_STALE_DAYS == 30
    now = datetime(2026, 9, 7, tzinfo=timezone.utc)
    assert stale_last_seen_cutoff(today=now) == 20260808
