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

The key is stamped per posting at source write, in jobs.json. For companies
in ROLE_CARD_COMPANIES the importer folds postings into cards before publish
(`fold_into_role_cards`): one `jobs` row per card, each posting a row in
public.job_postings (sql/create_job_postings.sql).
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter

from schema import MIN_JOB_DESCRIPTION_LEN, is_missing_jd_description

CARD_ID_PREFIX = "rc_"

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
    """The role before its description is known: the title minus its own city.

    Reading one posting per role first, and a card for a posting with no
    description, both mean "same role" by this key.
    """
    return _title_without_place(job_title, location)


def role_card_key(job_title, job_description, location) -> str:
    description = _normalized(job_description)
    if (
        len(description) >= MIN_JOB_DESCRIPTION_LEN
        and not is_missing_jd_description(job_description)
    ):
        return "jd:" + hashlib.sha256(description.encode("utf-8")).hexdigest()[:16]
    return "title:" + title_role_key(job_title, location)


def card_job_id(company: str, key: str) -> str:
    """Stable `jobs.job_id` for a card: same company and key, same card, every run."""
    digest = hashlib.sha256(f"{company}\x1f{key}".encode("utf-8")).hexdigest()[:20]
    return f"{CARD_ID_PREFIX}{digest}"


def _place(row: dict) -> str:
    return str(row.get("location_raw") or row.get("location") or "").strip()


def fold_into_role_cards(rows: list[dict]) -> list[dict]:
    """Postings -> one row per role card, in first-seen order.

    A card is its representative posting -- the first posting carrying the
    card's most common title -- with:
      job_id         the card's stable id (card_job_id)
      locations      every posting's place, most postings first
      open_postings  how many postings the card holds
      _postings      the postings themselves, for public.job_postings

    The representative's title, description and career-band provenance are
    kept as they are, so the source hash still proves the band. Postings
    without a role_card_key (an older jobs.json) get theirs computed here.
    """
    groups: dict[str, list[dict]] = {}
    for row in rows:
        posting_id = str(row.get("job_id") or "").strip()
        if not posting_id:
            continue
        key = row.get("role_card_key") or role_card_key(
            row.get("job_title"), row.get("job_description"), _place(row)
        )
        groups.setdefault(key, []).append(row)

    cards: list[dict] = []
    for key, postings in groups.items():
        company = str(postings[0].get("company_name") or "")
        titles = Counter(str(p.get("job_title") or "") for p in postings)
        top_title = max(titles, key=lambda t: (titles[t], -_first_index(postings, t)))
        representative = next(p for p in postings if str(p.get("job_title") or "") == top_title)
        places = Counter(_place(p) for p in postings if _place(p))
        locations = sorted(places, key=lambda c: (-places[c], c))
        card = {
            **representative,
            "job_id": card_job_id(company, key),
            "role_card_key": key,
            "location": locations[0] if locations else representative.get("location"),
            "locations": locations,
            "open_postings": len(postings),
            "_postings": [
                {
                    "posting_id": str(p.get("job_id")),
                    "job_title": str(p.get("job_title") or ""),
                    "location_raw": _place(p) or None,
                    "apply_url": str(p.get("apply_url") or ""),
                    "date_posted": str(p.get("date_posted") or "") or None,
                }
                for p in postings
            ],
        }
        cards.append(card)
    return cards


def _first_index(postings: list[dict], title: str) -> int:
    return next(i for i, p in enumerate(postings) if str(p.get("job_title") or "") == title)
