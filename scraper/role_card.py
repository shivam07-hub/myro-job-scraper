"""Which postings are one role card.

A volume hirer posts one role hundreds of times: Axis Bank's 10,729 postings
carry 620 distinct descriptions, Kotak's 10,000 carry about 420. Users should
see "Axis Bank · Teller · 456 openings", not 456 near-identical cards.

The rule is deterministic, like career band and seniority: within a company,
postings with the same description text are one role card. Titles are not
trusted for this. Kotak appends the city to many titles, so one role reads as
dozens of titles, while Wipro's "DEVELOPER L3" covers Java, COBOL and
Power Platform jobs with different descriptions.

A posting with no description has no text to compare, so it falls back to its
title with a trailing place name removed ("..._Thane" at a Thane posting).

The key is stamped per posting at source write, and only in jobs.json. The
card table that groups postings by it is a separate, later change.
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


def role_card_key(job_title, job_description, location) -> str:
    description = _normalized(job_description)
    if (
        len(description) >= MIN_JOB_DESCRIPTION_LEN
        and not is_missing_jd_description(job_description)
    ):
        return "jd:" + hashlib.sha256(description.encode("utf-8")).hexdigest()[:16]
    return "title:" + _title_without_place(job_title, location)
