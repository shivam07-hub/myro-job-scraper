-- Role cards for volume hirers: one `jobs` row per role, its postings here.
--
-- Axis Bank posts "Teller" 456 times with one description. With role cards on
-- (ROLE_CARD_COMPANIES), the importer publishes ONE `jobs` row per
-- (company, identical description) -- a role card -- and every posting
-- behind it as a row in public.job_postings: its own city, apply link and
-- sightings. Users see "Axis Bank · Teller · 456 openings", and per-city
-- apply links come from this table.
--
-- Every card-side system (enrichment, embeddings, Stage A, the listing
-- verifier, the feed) keeps reading `jobs` and so processes each role once.
--
-- Lifecycle:
--   * A posting seen in a complete run is upserted open (closed_at NULL).
--   * After a complete run, an open posting the run did not see is closed.
--     A partial run closes nothing, the same rule as `jobs`.
--   * A card with no open postings is simply absent from the snapshot, so
--     the existing `jobs` presence lifecycle closes it. Deleting the card
--     (True_Yodha's closed-listing unload) deletes its postings.
--
-- Writes are service-role only. Reads follow the card: a posting is public
-- while its card is live.
--
-- Run in the Supabase SQL editor. Idempotent.
--
-- The CHECK on jobs.open_postings is added NOT VALID and validated at the
-- end. An inline CHECK would scan the whole jobs heap (209 MB, 2026-11-30)
-- while holding the ACCESS EXCLUSIVE lock that ADD COLUMN takes, blocking
-- every read of the site for that long. VALIDATE scans under a lock that
-- blocks neither reads nor writes. Applied to production 2026-11-30.

SET lock_timeout = '5s';

ALTER TABLE public.jobs
  ADD COLUMN IF NOT EXISTS open_postings INTEGER;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conrelid = 'public.jobs'::regclass
       AND conname = 'jobs_open_postings_check'
  ) THEN
    ALTER TABLE public.jobs
      ADD CONSTRAINT jobs_open_postings_check
      CHECK (open_postings IS NULL OR open_postings >= 0) NOT VALID;
  END IF;
END;
$$;

COMMENT ON COLUMN public.jobs.open_postings IS
  'Role cards only: open postings behind this card (public.job_postings). NULL for an ordinary single listing.';

CREATE TABLE IF NOT EXISTS public.job_postings (
  company_name     TEXT        NOT NULL,
  posting_id       TEXT        NOT NULL,   -- the ATS's own requisition id
  card_job_id      TEXT        NOT NULL REFERENCES public.jobs(job_id) ON DELETE CASCADE,
  job_title        TEXT        NOT NULL,   -- the posting's own title (cards show the most common)
  location_raw     TEXT,
  location_city    TEXT,
  location_country TEXT,
  apply_url        TEXT        NOT NULL,
  date_posted      TEXT,
  first_seen       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  last_seen        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  closed_at        TIMESTAMPTZ,
  last_source_run_id UUID REFERENCES public.job_source_runs(id) ON DELETE SET NULL,
  PRIMARY KEY (company_name, posting_id)
);

-- "Openings for this card", newest first, and "is there one in my city?".
CREATE INDEX IF NOT EXISTS idx_job_postings_open_card
  ON public.job_postings (card_job_id, location_city)
  WHERE closed_at IS NULL;

-- Every posting of a card, open or closed. Deleting a jobs row (True_Yodha's
-- closed-listing unload) cascades here, and the partial index above cannot
-- find closed postings, so without this each deleted job would scan the
-- whole table. Added 2026-11-30 while the table was still empty.
CREATE INDEX IF NOT EXISTS idx_job_postings_card
  ON public.job_postings (card_job_id);

-- first_seen records discovery: written on INSERT, never moved by a re-sighting.
CREATE OR REPLACE FUNCTION public.job_postings_keep_first_seen()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
  NEW.first_seen := OLD.first_seen;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_job_postings_keep_first_seen ON public.job_postings;
CREATE TRIGGER trg_job_postings_keep_first_seen
BEFORE UPDATE ON public.job_postings
FOR EACH ROW EXECUTE FUNCTION public.job_postings_keep_first_seen();

ALTER TABLE public.job_postings ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "job postings follow their live card" ON public.job_postings;
CREATE POLICY "job postings follow their live card"
  ON public.job_postings FOR SELECT
  USING (
    closed_at IS NULL
    AND EXISTS (
      SELECT 1 FROM public.jobs AS j
       WHERE j.job_id = job_postings.card_job_id
         AND public.listing_is_live(j.*)
    )
  );

REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.job_postings FROM anon, authenticated;
GRANT SELECT ON public.job_postings TO anon, authenticated;

-- Scans jobs without blocking reads or writes (SHARE UPDATE EXCLUSIVE).
RESET lock_timeout;
ALTER TABLE public.jobs VALIDATE CONSTRAINT jobs_open_postings_check;
