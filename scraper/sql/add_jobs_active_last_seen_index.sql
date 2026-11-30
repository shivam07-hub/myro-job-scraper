-- Let the 30-day age close find stale active jobs without reading closed ones.
-- trusted_job_lifecycle._fetch_stale_active_ids selects job_id where
-- is_active and last_seen < today - 30 days. The only index on last_seen
-- (idx_jobs_last_seen) also holds every closed job, so the planner walked
-- ~8k old rows, most of them inactive, with ~3.4k cold disk reads:
-- 8.6s against PostgREST's 8s statement timeout (measured 2026-11-30).
-- That timeout failed the nightly Railway publish on 2026-11-27, 11-28
-- and 11-29, skipping the age close, the analytics refresh and the Stage A
-- hand-off. This partial index holds active rows only and covers job_id,
-- so the read is an index-only scan over the few hundred stale active jobs.
-- CONCURRENTLY builds without blocking writes; run it outside a transaction.

create index concurrently if not exists idx_jobs_active_last_seen
  on public.jobs (last_seen) include (job_id)
  where is_active;
