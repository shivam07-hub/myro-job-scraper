"""
Canonical schema definition for the job source-snapshot pipeline.

Single source of truth for:
  - Portal               — TypedDict for portal config dicts (ATS routing + metadata)
  - CANONICAL_FIELDS     — ordered field list (matches Supabase `jobs` table columns)
  - RAW_FIELD_MAP        — provider raw name → canonical name (for writer.to_canonical)
  - SKILL_FIELDS         — model-owned enrichment fields (enricher.py)
  - LEGACY_FIELD_ALIASES — older field names accepted when reading legacy files

Do not add fields here without also updating the Supabase DDL and CLAUDE.md.
"""
from __future__ import annotations
from typing import TypedDict

MIN_JOB_DESCRIPTION_LEN = 50
MISSING_JD_NOTE = (
    "No JD provided on the company page. Matching and skill extraction are "
    "unavailable for this role until a job description is published."
)


def is_missing_jd_description(value: str | None) -> bool:
    return (value or "").strip() == MISSING_JD_NOTE


def lacks_description(value: str | None) -> bool:
    """No usable description: empty, the placeholder, or too short to be one."""
    text = (value or "").strip()
    return len(text) < MIN_JOB_DESCRIPTION_LEN or text == MISSING_JD_NOTE


class Portal(TypedDict, total=False):
    """
    Typed portal config dict produced by portal_reader.parse_portals().

    Required fields (total=False means all optional at type-check level,
    but company/ats/endpoint are always populated by portal_reader).
    ATS-specific fields (workday_*, sr_id, board_token, lever_slug) are only
    present for their respective ATS type.
    """
    # Universal
    company:      str   # display name — must match company_industries.json key
    ats:          str   # workday | smartrecruiters | greenhouse | lever | phenom_api
                        # | phenom_ssr | yello | sap_jobs2web_html | pepsico_jobs_api
                        # | skima_careers | deloitte_usi
                        # | apple_jobs | cognizant_xml | tata_elxsi | vector_consulting
                        # | deshaw_india | google_careers | intouchcx | microsoft_careers
                        # | hilabs_careers | blackbrix_jobs | icims_html | trakstar
                        # | sap | oracle | eightfold | avature | talentbrew | custom | other
                        # | ashby | rippling | dejobs_rss | talent500
    endpoint:     str   # URL to hit
    careers_url:  str   # human-facing careers page (fallback / reference)
    js_required:  bool  # True → route through FirecrawlJSProvider
    india_only:   bool  # True → apply is_india() filter post-scrape
    status:       str   # raw emoji status string from KNOWN_PORTALS.md
    industry:     str   # from company_industries.json

    # Workday-specific
    tenant:               str
    instance:             str        # wd1 | wd3 | wd5 … | none (no pod in the host)
    career_site:          str        # career site slug in Workday URL
    workday_search_text:  str        # use searchText= filter (no India UUID)
    workday_facet_param:  str        # locationCountry | locations | locationHierarchy1 …
    workday_india_uuids:  list[str]  # one UUID (standard) or many (office-level)
    workday_it_facet_param: str
    workday_it_uuids:     list[str]

    # SmartRecruiters-specific
    sr_id:        str

    # Greenhouse-specific
    board_token:  str
    greenhouse_match_content: bool

    # Lever-specific
    lever_slug:   str

    # Talent500-specific
    talent500_company_slug: str

    # Phenom SSR-specific: only for a board several employers share. Facet
    # filters for the listing, and facet filters whose jobs are left out of it.
    phenom_fields:         dict[str, list[str]]
    phenom_exclude_fields: dict[str, list[str]]

# Ordered canonical field list — the schema of the written jobs.json.
# Mirrors the Supabase `jobs` table columns EXCEPT JSON-only fields:
# `skills` (written to JSON for diagnostics only; True_Yodha Stage A/B owns
# `job_skills`) and `candidate_profile*` (for `job_candidate_profiles`).
# Lifecycle columns (`first_seen`, `last_seen`, `is_active`,
# `change_fingerprint`) are owned by True_Yodha / Supabase, not written here.
CANONICAL_FIELDS: list[str] = [
    "job_id",
    "job_title",
    "job_description",         # full job description (kept for Tailor CV / detail view)
    "job_summary",             # extractive at scrape; LLM upgrade later (card body)
    "industry",
    "industry_group",
    "company_name",
    "location",
    "location_raw",
    "location_city",
    "location_country",
    "location_mode",
    "location_quality",
    "locations",
    "location_states",          # Indian states named or implied; importer derives the final list
    "apply_url",
    "source_url",
    "source_platform",
    "ingestion_source",
    "quality_status",
    "role_domain",
    "career_band",
    # Skills: ONE flat list. `skills` carries the structured {name, required_level}
    # objects consumed by csv_importer to write job_skills (the FK source of truth).
    # `main_skills` mirrors the same skill names (back-compat column True_Yodha reads
    # for chips); `side_skills` is deprecated and always [] (no primary/side split).
    # `skills` is a JSON-output field only — it is NOT a `jobs` table column
    # (see csv_importer._JOB_FIELDS, which gates the actual jobs upsert).
    "skills",
    "main_skills",
    "side_skills",
    # Candidate-profile fields are JSON-output only — imported into the
    # `job_candidate_profiles` table, not the `jobs` table.
    "candidate_profile",
    "candidate_profile_version",
    "candidate_profile_hash",
    "candidate_profile_model",
    "job_content_hash",        # scraper-owned change signal for True_Yodha job embeddings; not the vector
    # Role cards + read-once descriptions — JSON-output only, not `jobs` columns.
    "role_card_key",           # role_card.py: same description text within a company = one card
    "description_source",      # fetched | cached | shared ('' for providers without reuse)
    "description_parser",      # provider parser version that produced the description
    # Structured facts surfaced as card chips (kept OUT of the JD blob).
    "date_posted",             # original posting date string from the ATS
    "seniority_level",         # canonical ladder from source metadata, title, and JD
    "work_mode",               # provider's own onsite/hybrid/remote signal
    "min_years_experience",    # int or '' — "2–4 yrs" chip
    "max_years_experience",    # int or ''
    "batch_date",
]

# Maps scraper raw dict keys → canonical keys (used by writer.to_canonical).
# Only covers the non-obvious renames; identity mappings (company_name) are omitted.
RAW_FIELD_MAP: dict[str, str] = {
    "title":         "job_title",
    "raw_jd_text":   "job_description",
    "location_city": "location",
    "job_url":       "apply_url",
}

# Fields populated by LLM enrichment (Phase 2 of the pipeline).
# `skills` (structured {name, required_level}) is the real output; `main_skills`
# is the back-compat name mirror; `side_skills` is deprecated (always []).
SKILL_FIELDS: tuple[str, ...] = ("skills", "main_skills", "side_skills")

# Aliases from pre-Dump4 schemas — used by csv_importer.normalize_job for
# backward-compatible reading of older dump files.
LEGACY_FIELD_ALIASES: dict[str, list[str]] = {
    "job_title":       ["title"],
    "job_description": ["raw_jd_text", "job_description"],
    "location":        ["Location", "location_city", "location", "location_country", "location_raw"],
    "apply_url":       ["job_url", "apply_url"],
    "main_skills":     ["main_skills", "skills_required"],
    "side_skills":     ["side_skills", "skills_preferred"],
}
