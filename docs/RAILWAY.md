# Railway: source poll (OFF since 2026-12-23)

**Nothing runs here on its own.** The owner starts every run by hand on the
laptop: `caffeinate -i python scraper/daily_poll.py` from an up-to-date `main`.

Railway ran the scrape → resolve → publish on a timer from 2026-10-10, daily and
then weekly (Monday 01:00 IST) from 2026-12-01. The last timed run was
2026-12-21. The project, its volume and its variables are kept.

Two things keep it off:

- The service has no cron schedule, here or in `railway.json`.
- `scraper/railway_poll.sh` exits at once unless `RAILWAY_POLL_ENABLED=1`.
  Without a schedule Railway starts the container on every push to `main`, so
  the script itself has to refuse.

**To turn it back on:** set the variable `RAILWAY_POLL_ENABLED=1` on the
`daily-poll` service, set its cron schedule to `30 19 * * 0`, and add
`FIRECRAWL_CLOUD_API_KEY` if ICICI Bank and BNP Paribas should run there.

## What is in the repo

| File | Role |
|---|---|
| `Dockerfile` | Python 3.13 image with `scraper/requirements.txt` (Scrapling fetcher included). Outputs and logs are symlinked onto the volume at `/data`. |
| `.dockerignore` | Keeps every `.env` file, the 2.4 GB `All_CSV_Outputs/`, and `logs/` out of the image. |
| `railway.json` | Dockerfile build; no restarts; no schedule. |
| `scraper/railway_poll.sh` | Exits unless `RAILWAY_POLL_ENABLED=1`. Then checks the volume and the required secrets, then runs `daily_poll.py --scope india`. |

## Owner steps (secrets and login stay with you)

1. Install the CLI: `brew install railway`
2. Log in: `railway login`
3. In the Railway dashboard, create a project, add a service from the GitHub repo
   `shivam07-hub/myro-job-scraper`, branch `main` (merge PR #1 first).
4. In that service's **Variables**, paste the four required secrets from
   `scraper/.env`: `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `MYRO_BACKEND_URL`,
   `SCRAPE_WEBHOOK_TOKEN`. Optional: `MYRO_ANALYTICS_REFRESH_SECRET`. Do not
   set `FIRECRAWL_URL`: there is no Firecrawl stack in the container.
5. Tell Claude it's done.

## Claude steps after that

1. `railway link` to the service; `railway volume add --mount-path /data` (a few GB).
2. Confirm the cron schedule from `railway.json` is active.
3. Trigger one run, watch it end to end (publish + Stage A hand-off), and check
   `job_source_runs` in Supabase.
4. On the first green run, set the Codex automation `daily-trusted-career-poll`
   to `PAUSED` (decision 6).

## Notes

- Auto-written caches (`workday_registry.json`, `baseline_ledger.json`) live in
  the image, so each deploy resets them to the committed version. They are
  rebuilt during runs; commit learned entries from the laptop when they matter.
- A run takes ~10 hours. Railway skips a cron fire while the previous run is
  still going.
- Each full poll writes ~380 MB to the volume. `railway_poll.sh` passes
  `--keep-runs 3 --keep-log-days 14`, so a run first deletes output folders
  outside the newest three run dates and log files older than two weeks. The
  volume filled on 2026-10-21 without this, and every run then failed with
  `No space left on device` before publishing. The laptop passes neither flag
  and keeps its full history.
- Railway keeps container logs for about a week, and `csv_importer.py` logs only
  to stdout. `railway_poll.sh` copies each run to
  `/data/logs/railway_poll_<UTC stamp>.log`, which the two-week log retention
  also covers. Read it with `railway ssh` or `railway volume files`, which need
  a key from `railway ssh keys add`.
- One company failing to import no longer stops a publish. The others finish,
  the failed company skips lifecycle so none of its listings close, the age
  delist is skipped for that run, and publish exits 1 after the Stage A hand-off,
  so the Railway run still shows as failed. Re-run the publish for that date.
- Silence detection (no run at all) is True_Yodha's 36-hour staleness alert,
  not Railway's (decision 7).
