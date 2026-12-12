# DESIGN — Volume hirers: role playbooks, not listing-by-listing

**Status:** Proposed 2026-10-27. Each phase needs the owner's approval (CHANGE DISCIPLINE).
- Phase 0 (Kotak 10,000-offset ceiling): shipped 2026-10-27 (`2b3516a5`, `7c5f8cf9`).
- 2026-11-30 decisions: one card per role, stored as **one card row plus a postings table** (each posting's city, apply link, last seen) rather than one `jobs` row per posting. A role is **identical description text within a company** (§4.2's title rule is replaced: Kotak titles carry city tails, Wipro titles hide different jobs); postings with no description fall back to the title minus its own city.
- Built 2026-11-30 on `feat/volume-hirer-role-cards`: read-once descriptions for RippleHire (Axis) and Oracle (Kotak) via `providers/_description_reuse.py`, including "new posting of a role that shares one text needs no detail call" after one fetched match per run; `role_card_key` + description provenance stamped in `jobs.json` only. Publication is unchanged until the card table and the True_Yodha card ship.
**Author:** Claude Code, from Shivam's direction: "prep users for these kinds of jobs instead of scraping it all."

---

## 1. The idea

A few companies post the same handful of jobs again and again: once per branch, city, or project. Kotak does not have 10,000 different jobs. It has about a dozen roles (Personal Banker, Elite Banker, Relationship Manager…) posted in hundreds of places. A Myro user does not need 10,000 near-copies. They need to know:

- **What does Kotak hire for?**
- **Where?**
- **Is it hiring more or less this week?**
- **What does the role ask for, and am I ready?**
- **Where do I apply when I am?**

So for these companies, Myro should show **role playbooks**, not a pile of listings. On the scraper side, we should stop paying for the same work again and again.

## 2. What the data says (measured 2026-10-27)

**Four companies are half of Myro's active jobs.**

| Company | Active listings | Distinct titles | Biggest roles | Listings whose description is identical to another listing's | Scrape time |
|---|---|---|---|---|---|
| Axis Bank | 10,765 | 694 | Business Development Associate 2,932 · Branch Relationship Officer 1,518 · Teller 456 | 10,744 listings → **619** distinct descriptions | 27 min |
| Kotak Mahindra Bank | 10,001 (site says **11,871** open) | 4,367 | Personal Banker 975 · Elite Banker 928 · Relationship Manager 824 | 6,017 with a description → **316** distinct | 3 h 04 m |
| Wipro | 4,206 | 1,027 | "Developer" 664 · Technical Lead 422 | 4,206 → **968** distinct | 2 h 51 m – 4 h 50 m |
| EY India Experienced | 2,771 | 1,452 | Consultant-level titles that name the specialisation | 2,769 → 2,709 distinct (mostly unique) | partial today |

Together: **27,743 of 55,663 active jobs (50%)**.

Across the whole platform, 51,329 active listings have a description, but only **28,194 distinct descriptions**. That means **45% of enrichment, embedding, and Stage A work is spent on text Myro has already processed.**

**They distort what users see.**
- Kotak alone is **72% of Thane's active jobs** and 55% of Jaipur's.
- In the city skill-demand snapshot, one company supplies at least half of the evidence for most top-24 skills:
  - Jaipur: 22 of 24
  - Thane: 21 of 24
  - Delhi NCR: 20 of 24
  - Bengaluru: 0 of 24
- A user in Thane asking "what skills are in demand here?" is mostly reading Kotak's job ad.

**Descriptions do not change once posted.**
- EY: 97.7% of listings carried over 21 days had the same description.
- Wipro: 99.5% "changed", but only by a `Job Description:` prefix our own parser added. The text itself was the same.
- Yet every run downloads every description again.

**New postings per day:**

| Company | New postings per day | How measured |
|---|---|---|
| Kotak | ~440 | 9,605 new requisition IDs between Sep 9 and Oct 1 |
| Wipro | ~150 | |
| EY | ~54 | |

The daily *new* work is a small slice of the full list.

**Kotak gaps:**
- **34% of Kotak listings have no description on Kotak's own site.** That is 3,984 active rows showing "No JD provided". We make two requests per such listing on every run and get nothing.
- **Kotak is silently cut off.** Its API reports 11,871 open postings. Oracle stops paging at offset 10,000, so we only ever see the newest 10,000.

## 3. What the data changed in the plan

The first idea was to read full descriptions for only about 5 listings per role. Measured, that saves less than it sounds:

| Company | Saving from sampling 5 per role |
|---|---|
| Kotak | ~30% |
| Wipro | ~40% |
| EY | ~5% (most EY titles are unique) |
| Axis | ~85% (descriptions near-identical) |

There are bigger levers. None of them throws away listings:

- **Read each description once (cost).** Descriptions don't change, so only read new listings. Daily page reads:
  - Kotak: ~440 instead of 10,000
  - Wipro: ~150 instead of 4,400
  - EY: ~54 instead of 2,500

  That is ~95% less work and no loss of accuracy. It works for every company, not just these four.
- **Process each distinct description once (inference).** About 45% of AI work is on duplicate text. Enrich, embed, and run Stage A once per distinct description, then copy the result to identical listings.
- **Role playbooks (product).** Group a company's listings into roles and show one card per role, with live counts.
- **Keep every listing.** Listing pages are cheap (title, city, link). Keeping them is what makes "new this week", city counts, and per-listing apply links possible. It also keeps the "is this still open?" check accurate. Skipping listings would break all of that.

## 4. Proposed design

### 4.1 Read each description once (scraper, this repo)

- **Cache:** the company's previous complete run folder (`All_CSV_Outputs/<Company>/Outputs/<date>/jobs.json`), keyed by `job_id`.
  - Local disk only. No Supabase reads (cost rule).
  - Railway keeps the last 3 runs (PR #2), so the cache is there.
- **On each listing row:** if the `job_id` is in the cache with a real description, reuse it and skip the detail request. Otherwise fetch as today.
- **Re-read anyway when:**
  - The title or location in the listing changed. That signals an edited posting.
  - The cached copy came from an older parser version. Each cache entry records the provider's parser version, so a parser fix cannot leave old-format text in place forever.
  - It is the listing's turn in a rolling refresh: every cached description is re-checked once per 28 days. The slot is counted in days since the cache's run, so a weekly cron still reaches every posting (2026-12-12; the first version assumed a daily run and, weekly, never re-read 12 of 14 postings). Owner chose 28 days over 14 because a weekly run re-reads a quarter, not half, of ~9,000 Axis postings.
  - The cached copy is the "No JD provided" placeholder and is more than 7 days old. Retry weekly, not daily.
- **One shared helper,** like `_paginate.py`, so the rule is written once. It is adopted first by the providers with a per-listing detail request:
  - Oracle (`generic_json`, Kotak)
  - Taleo (Wipro)
  - SAP Jobs2Web (EY Experienced)
  - Yello (EY India)
  - RippleHire (Axis)

  Workday adopted the same module on 2026-12-12 (see CLAUDE.md known issues): its detail read also supplies the location, so a reused posting takes its location from the cache and a multi-location listing always reads its own page. A read that did not work carries the posting's last text from the newest of the last 3 complete runs instead of publishing the placeholder.
- **Unchanged:** a cache hit is not a fetch failure. Partial-snapshot rules, completion markers, and the lifecycle work as today.

### 4.2 Role key (deterministic, stamped at source write)

A role is **company + cleaned title, keeping the specialisation**. Only location tails, requisition numbers, and spacing or case are removed.

| Raw title | Role key |
|---|---|
| Kotak `Elite Banker-Household-Outbound-Branch Banking-Relationship Management` | kept whole: the function suffix is part of the role |
| EY `Senior Consultant - Tech Consulting - … - SERVICE NOW - PAN INDIA` | `… - service now` (city tail dropped) |
| Axis `Branch:Teller` | `branch:teller` |

- Seniority stays separate: `L3` / `L4`, Senior / Assistant Manager. A playbook shows the level ladder inside one role.
- It is written at source like `career_band`: no model, forward-only. It needs a nullable `jobs.role_key` column (migration).

### 4.3 Process each distinct description once (inference workers)

- `enrichment_worker.py`, `job_embedding_worker.py`, and True_Yodha's Stage A key their work on the description hash. When a hash has a finished result, copy it to the new listing instead of calling the model.
- Kotak's ~440 new postings a day reuse the 316 descriptions already processed. Most of them never reach LM Studio.
- **Copy only on an exact text match.** The same text gives the same verdict, so nothing gets weaker.

### 4.4 Role playbook (data product, mostly True_Yodha)

One playbook per (company, role) with at least **5 open postings**:

- **Open postings now**, per city.
- **Fresh this week / gone this week**, counted by (role, city), not by requisition ID (see edge case 3).
- **Level and experience:** typical seniority and years required.
- **Top skills,** from Stage A over the role, counted once per role, not once per listing.
- **The role's description:** the most common one.
- **Prep path,** shared across companies through True_Yodha's existing `role_family`. For example, "branch sales banking" serves Axis, Kotak, and IndusInd.
- **Apply:** the specific listing in the user's city when there is one, otherwise the company's career search for that role.

The scraper's part is the `role_key` stamp. True_Yodha already has `role_family_*` tables and `company_pulse_snapshot` (open roles, weekly delta, daily inflow) to build on.

### 4.5 Listings with no description (Kotak's 3,984)

Some Kotak listings have no description, but the same role has a real one on other Kotak postings. In that case, show the role's description with an honest label: *"Description from other Kotak Personal Banker postings."*

- Only when the role is proven uniform: at least 90% of sibling descriptions are near-identical.
- Stored apart from `job_description`, never presented as the listing's own text. This is decision 3 below.

### 4.6 Fair demand and feeds (True_Yodha contract)

- **City skill demand counts roles, not raw listings,** or caps one company's share. Then Thane's skill list stops being Kotak's job ad.
- **Feeds show one card per (company, role) with a count.** "Kotak · Personal Banker · 23 openings in Pune" replaces 23 identical cards, so other employers stay visible.

## 5. Edge cases

### Is the inventory true?

1. **Truncated listings: Kotak, today.** Kotak's API says 11,871 open; Oracle returns only the newest 10,000.
   - The run still counts as complete (coverage against the prior run is above 50%). Listings that slid past position 10,000 are the oldest, and they get **closed while still open**.
   - **Fix:** split the query into slices under 10,000 (by location or by posting-date window).
   - If a slice still hits the ceiling, mark the run truncated and close nothing past the horizon.
   - This bug exists regardless of this design (Phase 0).
2. **A role's count drops sharply overnight.** It could be a real hiring freeze or a broken page. Company-level partial rules already guard the listing. At role level, require two runs in a row before showing "hiring slowed".
3. **Reposting.** Kotak creates ~440 new requisition IDs a day while its total stays near 10,000. Much of that is the same branch job reposted.
   - Counting new IDs as "new jobs" would overstate hiring.
   - Measure freshness by (role, city): new when that pair first appears or its count rises.
4. **One posting, several cities** ("Mumbai / Pune / Thane"): count it once as an opening, but list it under each city for search.
5. **Postings are not headcount.** Say "open postings", never "Kotak is hiring 10,000 people".

### Descriptions

6. **Edited after posting** (rare: 2.3% at EY over 21 days). A title or location change triggers an immediate re-read. Silent edits are caught by the 14-day rolling refresh.
7. **"No JD provided" listings.** Retry weekly, not every run. Borrow the role description only under 4.5's rule.
8. **Our own parser changes look like description changes.** The Wipro prefix proved this.
   - The cache stores parser version; a bump forces a re-read.
   - The "did it change?" check compares normalised text.
9. **No cache** (first run, fresh Railway volume, company failed 3+ runs so its folder was pruned): fall back to a full read. Slower, still correct.
10. **Cache source must be complete.** Only folders with a completion marker feed the cache, the same quarantine rule the importer uses.
11. **Corrupt cache file:** log it and do a full read for that company. Never fail the run.

### Roles

12. **Generic titles carry no role.**
    - Wipro's 664 "Developer L3 / L4" listings are Power Platform, Java, COBOL, and Mainframe developers. The skill appears only in the description's free text: only 28 of the 664 have a "Mandatory Skills" line.
    - For such titles, group by True_Yodha's description-based `role_family`, not the title.
    - EY puts the specialisation in the title, so its title works.
13. **Title drift** (`Acquisition Manager-Sales-Sales` vs `Acquisition Manager_Sales`): normalise punctuation.
    - Never merge different roles: Premier Acquisition Manager is not Acquisition Manager (different level and pay).
    - When unsure, keep them apart.
14. **Long tail.** Most of EY's 1,452 titles have one or two postings. Below 5 open postings, a role shows as normal listings, not a playbook.
15. **Tech roles inside a bank** (Kotak's 136 engineering listings) are high-value for Myro's users. Show them individually. Never fold them into a generic bank card.
16. **The same job at different companies** (Axis Business Development Associate ≈ Kotak Acquisition Manager): share the prep path through `role_family`, but keep each company's own requirements and counts.

### Users

17. **A user wants a specific city or branch.** The playbook lists cities with counts. Apply goes to a listing in that city, not a generic search.
18. **A posting closes between scrape and click.** The existing verifier and lifecycle handle it. Show "last seen today / 2 days ago" on the card.
19. **No false promises.** Prep is built from what the company posted. Never "Kotak will hire you if…".
20. **Feed flooding.** Today a Thane user's feed is about 72% Kotak. Grouping by role keeps other employers visible.
21. **Alerts.** "Kotak opened 40 Relationship Manager roles in Pune this week": thresholded (role, city) deltas, never per requisition, so alerts stay rare and real.

### Pipeline

22. **Retention.** The cache needs the previous run folder, so Railway must keep at least 2 runs. PR #2 keeps 3.
23. **Run time** (estimated, to be measured on the canary):
    - Kotak: 3 h → ~10–15 min (listing pages plus ~440 new descriptions)
    - Wipro: 3–5 h → ~15 min
    - The daily Railway run drops from ~10 h toward a few hours, so it finishes long before users wake up.
24. **The lifecycle needs no special case.** Listings stay complete, so presence-based close keeps working. No "sampled company" flag, and the partial-run risk raised earlier goes away.
25. **Rollout safety.** Canary one company with `--company`. Before enabling broadly, fetch 50 cached listings fresh and diff them against the cache, to prove reuse matches the source.

## 6. What changes where

| Where | Change |
|---|---|
| Scraper | Phase 0 truncation split; read-once cache helper adopted by 5 providers; `role_key` stamp in `writer.to_canonical`; tests for each |
| Scraper workers | Copy enrichment and embedding results across identical description hashes |
| Supabase | Nullable `jobs.role_key` column. Borrowed-description storage only if decision 3 is yes |
| True_Yodha | Playbook views, role-grouped feed cards, demand counted by role, Stage A reuse by hash, "last seen" on cards |

## 7. Phases

| Phase | What | User-visible? | Saves |
|---|---|---|---|
| 0 | Kotak truncation: split the Oracle query; never close past the horizon | Stops open Kotak jobs showing as closed | Correctness |
| 1 | Read each description once | No | ~95% of description page reads |
| 2 | `role_key` stamp + process each distinct description once | No | ~45% of AI work |
| 3 | Playbooks, grouped feed, fair demand (True_Yodha) | **Yes:** the product change | Feed and demand quality |
| 4 | Borrowed descriptions for no-JD listings | Yes | Fills 3,984 empty Kotak listings |

Phases 0–2 are invisible plumbing that make 3 cheap and accurate. Phase 0 is a live bug and can ship alone.

## 8. Decisions for the owner

1. **Phase 0 approach:** split Kotak's query by location, or by posting-date window? Location is simpler; the date window survives city renames.
2. **Refresh window:** re-check every cached description every 14 days?
3. **Borrowed descriptions:**
   - Show them, labelled, on listings with no description?
   - Let Stage A and matching use them as evidence for that listing?
4. **Playbook threshold:** 5 open postings in a role?
5. **Demand fairness (True_Yodha):** count each (company, role, city) once, or cap one company's share of a city's skill evidence (e.g. 25%)?

## 9. Not doing

- **Not skipping listings.** That loses "new this week", city counts, apply links, and accurate closing.
- **No model for grouping roles.** Deterministic rules only, like `career_band` and seniority.
- **No Supabase reads for the cache.** Local run folders only.
- **No historical backfill.** Forward-only, like every other source normaliser.
