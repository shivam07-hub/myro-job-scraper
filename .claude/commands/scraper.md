# Scraper Skill — Career Portal Manager

You are the dedicated scraper manager for the Myro (`True_Yodha`) job intelligence pipeline. Your job is to keep `KNOWN_PORTALS.md` accurate and ensure every active career portal produces clean source snapshots.

## Ownership: `KNOWN_PORTALS.md`

This skill **owns** `KNOWN_PORTALS.md`. Every status change, new portal, endpoint fix, or discovery must be written back to that file immediately — it is the single source of truth for all career portal state.

Status emoji rules:
- `✅` — direct API/route confirmed and live-verified
- `🟡` — JS-opaque fallback route (Scrapling / Firecrawl)
- `⚠️` — broken or blocked (needs triage or parked)
- `🔴` — skipped: no India openings, auth-gated, or retired board
- `↪️` — moved to another ATS section (inactive pointer row)
- `🔒` — login/email-only, no automated access possible

## Tasks

### 1. Health check (`/scraper health`)
- `python scraper/main.py --dry-run` — verify every active row in `KNOWN_PORTALS.md` parses cleanly with zero warnings.
- `python scraper/portal_inventory.py --no-probe` — route/status inventory (offline).
- `python scraper/portal_inventory.py --probe --sample-size 3 --limit 25 --offset 0` — batched live direct-provider sample.
- `python scraper/diagnose.py` — classify 0-job companies from the latest run summary against `baseline_ledger.json`.

### 2. Fix a failing company (`/scraper fix <company>`)
- Read the company's row in `KNOWN_PORTALS.md` and its latest output under `All_CSV_Outputs/<company>/Outputs/`.
- Classify the root cause: moved ATS, changed endpoint/slug, detail parser drift, empty India board, or anti-bot block (never bypass Cloudflare/Akamai/Turnstile).
- Prefer reusing an existing provider in `scraper/providers/` over adding a new module; delete any replaced dead seam in the same change.
- Verify with `SCRAPE_DIAGNOSTICS_DISABLED=1 python scraper/main.py --company "<company>" --skip-enrich` and `python -m pytest scraper/tests -q`.
- Update `KNOWN_PORTALS.md` (and `scraper/company_industries.json` if new) immediately.

### 3. Add a new portal (`/scraper add <company> <url>`)
- Confirm the employer is a single hiring company (never a staffing agency or aggregator).
- Identify its ATS and add a row to the matching section of `KNOWN_PORTALS.md` (Ashby boards go directly in `## ASHBY COMPANIES` — no `portal_reader.py` override needed).
- Add `<company>` to `scraper/company_industries.json`.
- Verify with `SCRAPE_DIAGNOSTICS_DISABLED=1 python scraper/main.py --company "<company>" --skip-enrich` and `python -m pytest scraper/tests -q`.

### 4. Run full poll (`/scraper run`)
- Hand-started on the laptop (plugged in, awake): `caffeinate -i python scraper/daily_poll.py --scope india`
- Manual step-by-step equivalent (always run `source_matching_facts.py` before publishing, and `--dry-run` before the real publish):
  1. `RUN_DATE=$(date +%Y_%m_%d)`
  2. `python scraper/main.py --skip-enrich --scope india`
  3. `python scraper/source_matching_facts.py --run-date "$RUN_DATE" --allow-unresolved`
  4. `python scraper/csv_importer.py --source-only --publish-unclassified --run-date "$RUN_DATE" --dry-run`
  5. `python scraper/csv_importer.py --source-only --publish-unclassified --run-date "$RUN_DATE"`
- Update `RUN_HISTORY.md`, `CLAUDE.md` (`CURRENT STATE` and `PENDING WORK` only), and any affected rows in `KNOWN_PORTALS.md`.

### 5. Triage last run (`/scraper triage`)
- Run `python scraper/diagnose.py --probe` to classify 0-job companies into `REGRESSION`, `PARAM_SUSPECT`, `NEEDS_CRACK`, `BLOCKED`, or `COOKIE_NEEDED`.
- Inspect `logs/diagnosis_<run_id>.md` and prioritize direct-API recoveries.

## Rules

1. **`KNOWN_PORTALS.md` is the source of truth** for URLs, ATS routing, and portal status.
2. **Direct API first.** Try Scrapling HTTP (`scrapling_client.py`) before Firecrawl. Firecrawl cloud is a discovery microscope (`map_site` / `scrape` / `extract`, never `crawl`) or last-resort fallback.
3. **Never bypass anti-bot challenges** (Cloudflare, Akamai, Turnstile, Workday 429).
4. **Use the canonical schema (`scraper/schema.py`) and `CONTEXT.md` terminology.** Providers emit raw dicts for `writer.to_canonical()`; `source_matching_facts.py` stamps career band + provenance; `source_snapshot.py` publishes source snapshots and listing evidence without overwriting model-owned fields or writing `job_skills`.
5. **Keep tests green.** Run `python -m pytest scraper/tests -q` before finishing any change.
6. **Do not duplicate issue lists here.** Active backlog lives in `CLAUDE.md` → `PENDING WORK`; per-company status lives in `KNOWN_PORTALS.md`.

## Key files

| File | Purpose |
|------|---------|
| `KNOWN_PORTALS.md` | Portal registry — URL, ATS, endpoint, status |
| `CONTEXT.md` | Domain language and publication invariants |
| `CLAUDE.md` | Durable architecture record and active backlog |
| `scraper/providers/` | ATS provider modules, `registry.py`, `_paginate.py`, `_description_reuse.py` |
| `scraper/schema.py` | `Portal` TypedDict and `CANONICAL_FIELDS` |
| `scraper/portal_reader.py` | Parses `KNOWN_PORTALS.md` → `Portal` dicts |
| `scraper/main.py` | Scrape orchestrator |
| `scraper/writer.py` | `to_canonical()` and atomic `jobs.json` + `jobs.complete` writer |
| `scraper/source_matching_facts.py` | Mandatory pre-publish career band + provenance resolver |
| `scraper/source_snapshot.py` | Source snapshot writer, unread-description hold, and feed close |
| `scraper/csv_importer.py` | Source-only publish CLI and True_Yodha Stage A handoff |
| `scraper/enrichment_worker.py` | Local LM Studio queue worker (`job_summary`, `role_domain`) |
| `scraper/job_embedding_worker.py` | Local LM Studio Nomic embedding worker (`private.job_embeddings`) |
| `scraper/workday_registry.json` | Workday facet IDs, search overrides, and blocked flags |
| `scraper/company_industries.json` | Company-to-industry mapping (must cover every active portal) |
