# AGENTS.md

Guidance for coding agents (Codex, Claude, and others) working in `myro-job-scraper`.

Authoritative references — do not duplicate their tables or history here:
- **Architecture, pipeline contract, and active backlog:** `CLAUDE.md`
- **Domain language (preferred & avoided terms):** `CONTEXT.md`
- **Portal registry (source of truth):** `KNOWN_PORTALS.md`
- **One-page orientation:** `HANDOVER.md`
- **Chronological run log:** `RUN_HISTORY.md`

---

## SCOPE

All work must stay within the `myro-job-scraper/` directory. Do not read, write, or modify files outside this folder.

## CHANGE DISCIPLINE

Prefer running and reusing the existing pipeline code, configuration, CLI flags, scripts, and diagnostics before changing implementation.

- Do not write or modify code by default during scraper runs or pipeline iteration.
- First try existing commands, env flags, providers, importer dry-runs, logs, and diagnostics (`environment.py`, `diagnose.py --probe`).
- Only propose a code change after a concrete failure is observed and the existing code/config cannot handle it safely.
- Before writing code, discuss the failure, root cause, options, and tradeoffs with the user, then wait for explicit approval.
- User-requested documentation updates are allowed, but implementation files should stay untouched unless approved.

---

## LLM CONFIGURATION — Open-weight only (LM Studio default)

**No proprietary cloud AI APIs are permitted** (never set OpenAI, Anthropic, Groq, or similar cloud API keys). All inference runs through local LM Studio (`http://localhost:1234/v1`) or an explicitly allowlisted open-weight OpenAI-compatible endpoint (see `scraper/LM_STUDIO_PRESET.md`, `scraper/CLOUDFLARE_WORKERS_AI.md`).

- Check active env capabilities without printing secrets: `python scraper/environment.py` (`scraper/environment.py` is the single `load_dotenv` entry point).
- **One local inference worker at a time:** `enrichment_worker.py` and `job_embedding_worker.py` share an exclusive flock (`lm_worker_lock.py`); a second concurrent worker exits with code `3` by design.
- **Question-bank config** (`scraper/question_bank/`) intentionally refuses non-loopback LLM URLs.

---

## OPERATING RULES

1. **Direct ATS API first.** If an employer's ATS exposes a direct JSON/XML/HTML endpoint, use or add a provider in `scraper/providers/`. Try Scrapling HTTP (`scrapling_client.py`) before Firecrawl; keep Firecrawl cloud (`map_site` / `scrape` / `extract`, never `crawl`) as discovery microscope or last-resort fallback.
2. **Never bypass anti-bot challenges.** Do not attempt to bypass Cloudflare, Akamai, Turnstile, or TLS fingerprint blocks.
3. **Never touch `job_skills` or lifecycle state from this repo.** True_Yodha Stage A/B owns `job_skills`; True_Yodha `record_listing_evidence` owns `is_active` and hiding/archiving. `scraper/source_snapshot.py` writes source snapshots and listing evidence only, and never overwrites model-owned fields (`role_domain`, upgraded `job_summary`).
4. **Forward-only.** Never backfill historical Supabase rows.
5. **Single employers only.** Do not promote staffing agencies, aggregators, or microtask boards into `KNOWN_PORTALS.md`.
6. **Health counts are official only after `csv_importer.py` publication.** Treat scrape-only `main.py` counts and local run summaries as provisional diagnostics (`SCRAPE_DIAGNOSTICS_DISABLED=1` during local debugging).
7. **Follow `CONTEXT.md` language.** Prefer *source snapshot*, *feed close*, *listing evidence*, *truncated listing*, *unread description*, *carried description*, *shared description*, *company skill demand*; avoid *dump*, *raw JSON*, *delist/retire*, *cached copy*, *borrowed description*, *capped run*.

---

## COMMANDS

Run from `scraper/` (or prefix paths with `scraper/` from repo root):

```bash
# Tests (offline, ~10s — matches .github/workflows/tests.yml)
python -m pytest scraper/tests -q

# Environment & registry checks (read-only, no network)
python scraper/environment.py
python scraper/main.py --dry-run
python scraper/portal_inventory.py --no-probe

# Single-company debug scrape (provisional local snapshot, no LLM)
SCRAPE_DIAGNOSTICS_DISABLED=1 python scraper/main.py --company "Stripe" --skip-enrich

# Full hand-started run: scrape -> resolve -> publish (pinned run date)
caffeinate -i python scraper/daily_poll.py --scope india

# Manual step-by-step equivalent (source_matching_facts.py is MANDATORY before publish)
RUN_DATE=$(date +%Y_%m_%d)
python scraper/main.py --skip-enrich --scope india
python scraper/source_matching_facts.py --run-date "$RUN_DATE" --allow-unresolved
python scraper/csv_importer.py --source-only --publish-unclassified --run-date "$RUN_DATE" --dry-run
python scraper/csv_importer.py --source-only --publish-unclassified --run-date "$RUN_DATE"

# Local inference drain (runs hourly on laptop via launchd)
python scraper/daily_cycle.py --inference-only

# Self-healing failure triage (after a run)
python scraper/diagnose.py
python scraper/diagnose.py --probe
```

- `--company-cap` defaults to `0` (unlimited) so feed close compares complete listings.
- Never pass `--resume` on a fresh run — it skips companies with an existing output folder.
- Polls are hand-started on the laptop; Railway polling is off (`docs/RAILWAY.md`).

---

## KEY FILES

| Path | Role |
|---|---|
| `KNOWN_PORTALS.md` | Portal registry (source of truth for URLs, ATS routing, and status) |
| `scraper/portal_reader.py` | Parses `KNOWN_PORTALS.md` into typed `Portal` dicts |
| `scraper/providers/` | One module per ATS + `registry.py`, `_paginate.py`, `_description_reuse.py` |
| `scraper/schema.py` | `Portal` TypedDict and `CANONICAL_FIELDS` contract |
| `scraper/writer.py` | `to_canonical()` and atomic `jobs.json` + `jobs.complete` snapshot writer |
| `scraper/source_matching_facts.py` | Mandatory pre-publish career band + provenance resolver |
| `scraper/source_snapshot.py` | Source snapshot writer, unread-description hold, and feed close |
| `scraper/csv_importer.py` | CLI orchestrating `--source-only` publish and Stage A webhook handoff |
| `scraper/enrichment_worker.py` | Forward-only `pgmq` enrichment worker (`job_summary`, `role_domain`) |
| `scraper/job_embedding_worker.py` | Source-first Nomic 768-dim embedding worker (`private.job_embeddings`) |
| `scraper/diagnose.py` + `scraper/heal/` | Failure classification, live route probing, and fix diff proposals |
| `scraper/discovery/` | Free board-directory harvester (`harvest_boards.py`, `ats_probes.py`) |
| `scraper/tests/` | Offline `pytest` test suite (interface-level guards) |
