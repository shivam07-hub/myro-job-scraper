"""Accenture's careers site lists 15,674 jobs Myro does not have. Until Myro shows
one card per role, a run updates the ones it has and adds none."""
from test_namespaced_job_lifecycle import _Db, _publish


def _held(job_id: str, company: str = "Accenture") -> dict:
    return {"job_id": job_id, "company_name": company, "company_id": f"{company.lower()}-id",
            "is_active": True, "listing_confidence": "active", "job_description": "No JD provided"}


def test_a_run_updates_the_jobs_myro_has_and_adds_none(tmp_path) -> None:
    db = _Db([_held("R1"), _held("R2")])

    _publish(db, tmp_path, "Accenture", ["R1", "R2", "R3"], "2026_12_24")

    assert {row["job_id"] for row in db.tables["jobs"]} == {"R1", "R2"}
    assert db.job("R1")["job_description"] == "Support the documented source team."
    assert db.told[0] == ("listed", {"R1", "R2"})


def test_another_companys_job_with_the_same_id_is_not_ours(tmp_path) -> None:
    db = _Db([_held("R1"), _held("29401", "WESCO")])

    _publish(db, tmp_path, "Accenture", ["R1", "29401"], "2026_12_24")

    assert {row["job_id"] for row in db.tables["jobs"]} == {"R1", "29401"}
    assert db.job("29401")["company_name"] == "WESCO"
    assert db.told[0] == ("listed", {"R1"})


def test_every_other_company_still_adds_its_new_jobs(tmp_path) -> None:
    db = _Db([_held("R1", "Nokia")])

    _publish(db, tmp_path, "Nokia", ["R1", "R2"], "2026_12_24")

    assert {row["job_id"] for row in db.tables["jobs"]} == {"R1", "R2"}
