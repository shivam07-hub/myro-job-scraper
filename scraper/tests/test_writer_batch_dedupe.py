from __future__ import annotations

import json

from schema import MISSING_JD_NOTE
from writer import save_jobs


def _job(job_id):
    return {"job_id": job_id, "job_title": f"Role {job_id}", "job_description": "A" * 120}


def test_save_jobs_dedupes_existing_and_current_batch_ids(tmp_path):
    path, new_count = save_jobs(
        "Example",
        [_job("one"), _job("one"), _job("two")],
        output_base=str(tmp_path),
        run_date="2026_08_13",
    )
    assert new_count == 2
    assert [job["job_id"] for job in json.loads(open(path, encoding="utf-8").read())] == ["one", "two"]

    path, new_count = save_jobs(
        "Example",
        [_job("two"), _job("three"), _job("three")],
        output_base=str(tmp_path),
        run_date="2026_08_13",
    )
    assert new_count == 1
    assert [job["job_id"] for job in json.loads(open(path, encoding="utf-8").read())] == ["one", "two", "three"]


def _saved(tmp_path, *descriptions):
    for text in descriptions:
        path, _ = save_jobs(
            "Example", [{**_job("one"), "job_description": text}], output_base=str(tmp_path), run_date="2026_12_24",
        )
    (job,) = json.loads(open(path, encoding="utf-8").read())
    return job["job_description"]


def test_a_later_read_the_same_day_replaces_the_earlier_one(tmp_path):
    """A blocked morning run left 1,810 jobs with no description in the day's file,
    and they beat the ones the afternoon run read in full."""
    assert _saved(tmp_path, MISSING_JD_NOTE, "Real text. " * 20) == "Real text. " * 20
    assert _saved(tmp_path, "Old text. " * 20, "New text. " * 20) == "New text. " * 20


def test_a_later_read_without_text_does_not_erase_the_text(tmp_path):
    assert _saved(tmp_path, "Real text. " * 20, MISSING_JD_NOTE) == "Real text. " * 20
