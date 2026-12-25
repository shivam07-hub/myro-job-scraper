#!/bin/sh
# Hourly laptop entry point (launchd: ops/launchd/com.myro.inference-drain.plist).
# Checks Supabase queues first (~8ms, zero LM Studio load when empty or while a
# local scrape/publish is active), drains a daytime or overnight Micro-safe
# slice, and explicitly unloads both models as soon as each stage finishes.
set -eu

REPO="/Users/incognito/myro-job-scraper"
LOG="$REPO/logs/inference_$(date +%Y_%m_%d).log"
mkdir -p "$REPO/logs"

cd "$REPO/scraper"
echo "=== $(date '+%Y-%m-%d %H:%M:%S') inference-only start" >> "$LOG"
ENRICH_FORCE_LLM=1 /opt/anaconda3/bin/python daily_cycle.py --inference-only --adaptive-budget >> "$LOG" 2>&1
