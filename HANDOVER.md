# HANDOVER — Job Scraper & Skill Intelligence Pipeline

**Audience:** incoming CTO · **Updated:** 2026-12-24 (first written 2026-06-08) · **Maintainer:** Shivam

A one-page orientation. Deep reference lives in `CLAUDE.md` (architecture,
current state, pending work), `KNOWN_PORTALS.md` (per-portal config),
`RUN_HISTORY.md` (run log), `docs/RAILWAY.md` (the schedule).

---

## 1. What this is

A hand-started pipeline that scrapes corporate job postings (India-first) directly
from company career portals and publishes them to Supabase. Downstream, the
**True_Yodha** product (Myro) turns that into skill intelligence for users:
which skills are being hired for in the AI age, and how to build them.

**Core rule:** if a company's ATS exposes a direct API, we use it. Scrapling
(plain HTTP fetch) and then Firecrawl (headless browser) are fallbacks for
JS-opaque portals, not the default — it keeps cost and fragility down.

---

## 2. Architecture

```
KNOWN_PORTALS.md            portal config (URL, ATS type, company)  ── 395 portals, 74 ATS types
        │
        ▼
main.py + providers/        one module per ATS → direct API → jobs.json   ── 70 registered providers
        │
        ▼
source_matching_facts.py    MANDATORY: stamps career_band + provenance (deterministic rules)
        │
        ▼
csv_importer.py             --source-only publish: upsert, listing evidence, location, feed close
        │                   (job is live immediately; hands run_id to True_Yodha Stage A)
        ▼
enrichment_worker.py        later, on local LM Studio: job_summary + role_domain
job_embedding_worker.py     later, on local LM Studio: semantic-search vectors
        │
        ▼
diagnose.py + heal/         Phase 4 self-healing: classify failures, probe routes, propose fixes
```

**Where it runs (since 2026-12-23):** the owner starts `daily_poll.py`
(scrape → resolve → publish) by hand on the laptop. The Railway timer that ran it
from 2026-10-10 is off. The laptop also drains inference through an hourly
launchd agent (`daily_cycle.py --inference-only`).
Publication never waits for a model.

**Who owns skills:** the `job_skills` table is written by True_Yodha's skill
engine (Stage A / Stage B), not by this pipeline. The importer only reports
taxonomy drift.

---

## 3. Current state (read-only, 2026-12-24)

| Metric | Value |
|---|---|
| Active jobs in Supabase | 69,189 (snapshot 2026-12-23) |
| Skill taxonomy | 35,108 Lightcast L3 skills |
| Portals configured | 395 across 74 active ATS types |
| Enrichment backlog | about 1,000 jobs |
| Last full publish | 2026-12-21: 235 companies, 51,185 openings seen |

---

## 4. What works / what's pending

**Works**
- Direct-API scraping across 74 active ATS types; "crack once, reuse forever" registries
  (`workday_registry.json`, `generic_registry.json`) so a solved portal stays solved.
- Source-first publication: jobs go live without waiting for AI; summaries,
  role domains and embeddings arrive later as upgrades and never get overwritten
  by a re-scrape.
- Feed close & listing evidence: jobs missing from a complete listing are reported as
  missing; a truncated or partial run closes nothing. A job nobody confirmed for 30 days
  is hidden by True_Yodha.
- **Self-healing diagnostic:** `diagnose.py` auto-classifies every run's
  0-job companies into buckets (regression / param-suspect / needs-crack /
  blocked / cookie-needed), live-probes the recoverable routes, and proposes
  fixes as reviewable diffs.
- Shared paginator `providers/_paginate.py` (zwayam, eightfold, rippling, and others
  use it; remaining providers adopt it when next touched).

**Pending / known** (full list: `CLAUDE.md` → PENDING WORK)
- Next full hand-started run will verify the merged location rules (PR #42), newly
  added/recovered direct portals (Accenture Elastic full-JD route, Publicis Sapient,
  Rippling, Sanas, Persistent Systems, Juspay, Societe Generale, Thoughtworks, MSCI),
  and first-run employer counts.
- Workday challenges the reader on most tenants, so many of its jobs carry unread descriptions or age out unseen.
- Portals with no durable route (Vehere, Avendus, IndusInd, Uber, Confluent, Tech Mahindra, Darwinbox boards) are parked.
- Scale-out toward 10k companies: the discovery engine works; execution is left.

---

## 5. How to run

```bash
cd scraper

python environment.py              # which capabilities this env can run (no secret values)

# A full run: scrape → resolve → publish, run date pinned (up to ~10 hours, laptop plugged in)
caffeinate -i python daily_poll.py --scope india

# The same steps by hand
RUN_DATE=$(date +%Y_%m_%d)
python main.py --skip-enrich --scope india
python source_matching_facts.py --run-date "$RUN_DATE" --allow-unresolved
python csv_importer.py --source-only --publish-unclassified --run-date "$RUN_DATE" --dry-run
python csv_importer.py --source-only --publish-unclassified --run-date "$RUN_DATE"

# Inference lane (what the laptop runs hourly)
python daily_cycle.py --inference-only

# Phase 4 — self-healing diagnostic (after a scrape)
python diagnose.py                 # classify failures → logs/diagnosis_<run>.md
python diagnose.py --probe         # live re-test recoverable routes
python diagnose.py --propose       # emit reviewable fix diffs

# Tests
python -m pytest -q
```

---

## 6. Where to look

| Question | File |
|---|---|
| How a given company is scraped | `KNOWN_PORTALS.md` + `scraper/providers/<ats>.py` |
| Domain language and invariants | `CONTEXT.md` |
| Full architecture, schema, open work | `CLAUDE.md` |
| Railway status (OFF since 2026-12-23) | `docs/RAILWAY.md` |
| Async enrichment contract | `scraper/ASYNC_ENRICHMENT.md` |
| What happened in past runs | `RUN_HISTORY.md` |
| Why a run had 0-job companies | `logs/diagnosis_<run_id>.md` (generated) |
| Downstream product spec | `True_Yodha/` repo |
