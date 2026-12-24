# Job feed publication

Source snapshots of company career listings, published into the live job feed.

## Language

**Source snapshot**:
The scrape-owned fields of a job from one complete run date — title, JD, location, apply URL, seniority, career band, and a first-fill extractive card summary.
_Avoid_: dump, scrape blob, raw JSON

**Source snapshot writer**:
The module that writes a **Source snapshot** and then closes the feed. Callers do not know PostgREST column-union. Physical delete is True_Yodha after a one-hour quarantine.
_Avoid_: importer internals, upsert helper, lifecycle hook

**Model-owned field**:
A column the open-weight enrichment pass upgrades (`job_summary` once filled, `role_domain`, enrichment hashes/status). A **Source snapshot** must not NULL or overwrite a non-empty one.
_Avoid_: enrichment payload, LLM columns

**Feed close**:
After a complete source write: **Listing evidence** for every posting the company's list showed (`listed`) or did not (`missing`, from a complete list only). Closed listings wait one hour; True_Yodha archives them to disk then deletes.
_Avoid_: delist, deactivate, retire (unload is a later True_Yodha step)

**Listing evidence**:
What a run saw about a posting, dated when the company's list was read, not when it was published. The scraper reports it; True_Yodha decides whether the listing is live, and a database trigger rejects anyone else.
_Avoid_: lifecycle update, status write

**Truncated listing**:
A provider listing that stopped before its end, like Workday past about 2,000 postings. What it showed is open; what it did not reach proves nothing. The run publishes and stamps what it saw, records `partial`, and closes nothing. Past Workday's ceiling the list is also read in parts, by its own filters (`providers/_workday_slices.py`): that confirms the jobs Myro already has, and adds none.
_Avoid_: capped run (a company cap is a choice; this is the source stopping)

**Unread description**:
A posting whose description this run could not read: the read was blocked or failed, or the run stopped before reaching it. It proves the posting is open and says nothing about its text. Publication never lets one replace a real description the feed already holds, nor the hashes, band, seniority or summary derived from it; it only records the sighting.
_Avoid_: missing JD, empty description (an **Empty page** is a read that worked and found no text)

**Carried description**:
The last real text of a posting, kept from a recent complete run folder when this run could not read it. It is the company's own text, possibly older than the posting's current wording, and is re-read once per refresh window.
_Avoid_: cached copy, fallback text

**Shared description**:
The text a new posting is given without its own read, because its title carried one text on at least 5 postings and 95% of them last run, and one new posting of that title just read the same text. Never applied to a posting that needs its own page (a multi-location Workday listing).
_Avoid_: borrowed description (that is the labelled, separately stored role text for postings whose page has none; not built)

**Company skill demand**:
One company's current hiring skills, one row per skill, including a skill that has fallen to zero jobs.
_Avoid_: skill profile, job_skills, taxonomy

## Relationships

- A **Source snapshot writer** publishes one **Source snapshot** per company in the run, then performs **Feed close**
- A **Model-owned field** is never written by a **Source snapshot** except first-fill empty `job_summary`
- A **Source snapshot** row that carries an **Unread description** is written as a sighting (that it is open, and its current link) when the job already holds a real description; a new job, or one that never had text, is written in full
- Providers decide each posting's description through one module (`DescriptionReuse.describe` / `describe_all`): reuse it, share it, read it, or carry it; a provider supplies only how to read one posting
- A nightly **Source snapshot** publish leaves **Company skill demand** unchanged. A complete full import refreshes it.

## Example dialogue

> **Dev:** "Can the importer omit `job_summary` on rows that already have an LLM card so we don't overwrite them?"
> **Domain expert:** "Omit is the **Source snapshot** policy. The **Source snapshot writer** must make omit safe: PostgREST treats a missing key in a mixed batch as NULL, which wipes a **Model-owned field**."
>
> **Dev:** "Does the nightly publish also refresh which skills this company is hiring for?"
> **Domain expert:** "No. That is **Company skill demand**, and only a complete full import refreshes it. The nightly **Source snapshot** leaves it alone."

## Flagged ambiguities

- "empty" description: an **Empty page** (read worked, the company's page has none; retried weekly) is not an **Unread description** (we could not read it; retried next run). Rows written before descriptions were stamped cannot tell them apart, so Workday treats an old row with no text as unread
- "retire" in True_Yodha verifier logs means archive-then-delete after the one-hour clock, not hiding a job nobody confirmed for 30 days
