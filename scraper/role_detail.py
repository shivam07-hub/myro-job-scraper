"""The skill and years a job states, for telling two jobs with one title apart.

Accenture posts 2,775 "Custom Software Engineer" jobs in Bengaluru. The title says
nothing; the text says "Must have skills : SAP ABAP ... Minimum 5 year(s)". Its
operations jobs write "Skill required: Record To Report - Account Reconciliations
Designation: ... Years of Experience: 3 to 5 years".

Myro adds this to the title to decide which jobs are the same role
(`public.job_role`, True_Yodha spec #82). It is only ever what the job itself
states in one of these lines: a job without one has none, and its title decides.
"""
from __future__ import annotations

import re

_SKILL = (
    re.compile(r"\bmust have skills?\s*:\s*(.{2,120}?)\s*(?:good to have|minimum)\b", re.IGNORECASE),
    re.compile(r"\bskill required\s*:\s*(.{2,120}?)\s*designation\s*:", re.IGNORECASE),
)
_YEARS = (
    re.compile(r"\bminimum\s*:?\s*(\d+(?:\.\d+)?)\s*year", re.IGNORECASE),
    re.compile(r"\byears of experience\s*:?\s*(\d+)\s*(?:to|-|–)\s*\d+", re.IGNORECASE),
)


def stated_role_detail(description: str | None) -> str | None:
    """``"SAP ABAP · 5"``: the must-have skill, and the least years it accepts."""
    text = " ".join(str(description or "").split())
    skill = _first(_SKILL, text)
    if skill is None:
        return None
    years = _first(_YEARS, text)
    return f"{skill} · {years}" if years else skill


def _first(patterns: tuple[re.Pattern[str], ...], text: str) -> str | None:
    for pattern in patterns:
        if found := pattern.search(text):
            return found[1].strip(" .,;-–")
    return None
