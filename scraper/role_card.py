"""Which postings share a role title or description text.

`title_role_key` strips a posting's own trailing city so `DescriptionReuse`
can group same-role postings before fetching detail pages. `role_card_key`
hashes a description (falling back to `title_role_key` when no description
exists) and is stamped in `jobs.json` for local diagnostics.

Role grouping on Myro itself lives in True_Yodha (`public.job_role`, spec #82);
scraper-side card folding was retired in spec #82 step R6.
"""
from __future__ import annotations

import hashlib
import re

from schema import MIN_JOB_DESCRIPTION_LEN, is_missing_jd_description

_SEPARATORS = re.compile(r"[\s_\-:/|,]+")


def _normalized(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def _title_without_place(title: str, location: str) -> str:
    city = str(location or "").split(",")[0].strip()
    text = str(title or "")
    if city:
        text = re.sub(rf"[\s_\-:/|,]+{re.escape(city)}\s*$", "", text, flags=re.IGNORECASE)
    return _SEPARATORS.sub(" ", text).strip().lower()


def title_role_key(job_title, location) -> str:
    """The role before its description is known: the title minus its own city."""
    return _title_without_place(job_title, location)


def role_card_key(job_title, job_description, location) -> str:
    description = _normalized(job_description)
    if (
        len(description) >= MIN_JOB_DESCRIPTION_LEN
        and not is_missing_jd_description(job_description)
    ):
        return "jd:" + hashlib.sha256(description.encode("utf-8")).hexdigest()[:16]
    return "title:" + title_role_key(job_title, location)
