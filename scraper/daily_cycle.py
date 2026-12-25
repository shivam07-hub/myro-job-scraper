#!/usr/bin/env python3
"""Run one complete source-first daily cycle.

Order is deliberate for low-memory local operation:
1. poll career sources and publish source fields;
2. start/load the local embedding model and embed newly published jobs;
3. start/load the configured generative model when necessary;
4. drain the forward-only enrichment queue to zero.

Remote allowlisted open-weight inference skips the LM Studio bootstrap.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Callable
from urllib.parse import urlparse

import httpx
import requests
from postgrest.exceptions import APIError
from supabase import create_client

from lm_worker_lock import (
    BACKEND_UNAVAILABLE_EXIT,
    BUSY_EXIT_CODE,
    INFERENCE_UNAVAILABLE_EXIT,
    is_publish_active,
)

from config import (
    INFERENCE_API_KEY,
    INFERENCE_BASE_URL,
    INFERENCE_MODEL,
    INFERENCE_PROVIDER,
    JOB_EMBEDDING_API_KEY,
    JOB_EMBEDDING_BASE_URL,
    JOB_EMBEDDING_MODEL,
)


ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parent
LOG_DIR = REPO_ROOT / "logs"

_IST = timezone(timedelta(hours=5, minutes=30))
_TRANSIENT_BACKEND_CODES = frozenset({"57014", "53300", "57P03", "PGRST000", "PGRST002", "PGRST003"})


@dataclass(frozen=True)
class DrainBudget:
    """Time-of-day drainage slice sized for Supabase Micro + interactive Mac use."""

    window: str  # "daytime" | "overnight"
    max_embeddings: int
    embedding_batch_size: int
    embedding_pause_seconds: float
    max_messages: int
    enrichment_pause_seconds: float
    max_stage_seconds: int


def select_drain_budget(now: datetime | None = None) -> DrainBudget:
    """Overnight (01:00-07:00 IST) clears big backlogs; daytime (07:00-01:00 IST)
    keeps small bounded slices so neither the Mac nor Supabase Micro stalls."""
    moment = (now or datetime.now(_IST)).astimezone(_IST)
    if 1 <= moment.hour < 7:
        return DrainBudget(
            window="overnight",
            max_embeddings=640,
            embedding_batch_size=16,
            embedding_pause_seconds=1.5,
            max_messages=400,
            enrichment_pause_seconds=0.25,
            max_stage_seconds=2100,
        )
    return DrainBudget(
        window="daytime",
        max_embeddings=128,
        embedding_batch_size=16,
        embedding_pause_seconds=1.5,
        max_messages=60,
        enrichment_pause_seconds=0.25,
        max_stage_seconds=600,
    )


def _is_transient_backend_error(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException)):
        return True
    if isinstance(exc, APIError) and getattr(exc, "code", None) in _TRANSIENT_BACKEND_CODES:
        return True
    text = str(exc).lower()
    return "statement timeout" in text or "schema cache" in text


def peek_inference_work(sb=None) -> dict[str, bool]:
    """Cheap indexed DB peek (~8ms) before touching LM Studio.

    Returns which stages actually have claimable work. If Supabase credentials
    are absent (local unit dry runs), falls open so explicit CLI runs still work.
    """
    if sb is None:
        url = (os.getenv("SUPABASE_URL") or "").strip()
        key = (os.getenv("SUPABASE_SERVICE_KEY") or "").strip()
        if not url or not key:
            return {
                "embeddings_due": True,
                "enrichment_priority_due": True,
                "enrichment_queue_due": True,
                "enrichment_due": True,
            }
        sb = create_client(url, key)
    data = sb.rpc("inference_work_pending", {}).execute().data
    payload = data if isinstance(data, dict) else {}
    embeddings_due = bool(payload.get("embeddings_due"))
    priority_due = bool(payload.get("enrichment_priority_due"))
    queue_due = bool(payload.get("enrichment_queue_due"))
    return {
        "embeddings_due": embeddings_due,
        "enrichment_priority_due": priority_due,
        "enrichment_queue_due": queue_due,
        "enrichment_due": priority_due or queue_due,
    }


def build_commands(
    *,
    python: str,
    scope: str,
    company_cap: int,
    company: str | None,
    max_messages: int,
    max_embeddings: int,
    embedding_batch_size: int = 16,
    embedding_pause_seconds: float | None = None,
    enrichment_pause_seconds: float | None = None,
    max_stage_seconds: int | None = None,
) -> tuple[list[str], list[str], list[str]]:
    poll = [
        python,
        str(ROOT / "daily_poll.py"),
        "--scope",
        scope,
        "--company-cap",
        str(company_cap),
    ]
    if company:
        poll.extend(["--company", company])
    embeddings = [
        python,
        str(ROOT / "job_embedding_worker.py"),
        "--batch-size",
        str(embedding_batch_size),
    ]
    if embedding_pause_seconds is not None:
        embeddings.extend(["--batch-pause-seconds", str(embedding_pause_seconds)])
    if max_stage_seconds is not None and max_stage_seconds > 0:
        embeddings.extend(["--max-duration-seconds", str(max_stage_seconds)])
    embeddings.extend(["--max-jobs", str(max_embeddings)])

    worker = [
        python,
        str(ROOT / "enrichment_worker.py"),
        "--batch-size",
        "10",
    ]
    if enrichment_pause_seconds is not None:
        worker.extend(["--write-pause-seconds", str(enrichment_pause_seconds)])
    if max_stage_seconds is not None and max_stage_seconds > 0:
        worker.extend(["--max-duration-seconds", str(max_stage_seconds)])
    worker.extend(["--max-messages", str(max_messages)])
    return poll, embeddings, worker


def _run(command: list[str], *, env: dict[str, str]) -> dict:
    started = datetime.now().astimezone()
    completed = subprocess.run(command, cwd=ROOT, env=env, check=False)
    ended = datetime.now().astimezone()
    return {
        "command": command,
        "returncode": completed.returncode,
        "started_at": started.isoformat(),
        "ended_at": ended.isoformat(),
        "duration_seconds": round((ended - started).total_seconds(), 3),
    }


def _model_ids() -> set[str] | None:
    headers = {"Authorization": f"Bearer {INFERENCE_API_KEY}"}
    try:
        response = requests.get(
            f"{INFERENCE_BASE_URL.rstrip('/')}/models",
            headers=headers,
            timeout=5,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        return None
    return {
        str(item.get("id"))
        for item in (payload.get("data") or [])
        if isinstance(item, dict) and item.get("id")
    }


def _embedding_model_ids() -> set[str] | None:
    headers = {"Authorization": f"Bearer {JOB_EMBEDDING_API_KEY}"}
    try:
        response = requests.get(
            f"{JOB_EMBEDDING_BASE_URL.rstrip('/')}/models",
            headers=headers,
            timeout=5,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        return None
    return {
        str(item.get("id"))
        for item in (payload.get("data") or [])
        if isinstance(item, dict) and item.get("id")
    }


def _wait_for_model(timeout_seconds: int) -> set[str]:
    deadline = time.monotonic() + timeout_seconds
    last_ids: set[str] = set()
    while time.monotonic() < deadline:
        ids = _model_ids()
        if ids is not None:
            last_ids = ids
            if INFERENCE_MODEL in ids:
                return ids
        time.sleep(2)
    raise RuntimeError(
        f"LM Studio model {INFERENCE_MODEL!r} was not ready within {timeout_seconds}s; "
        f"loaded={sorted(last_ids)}"
    )


def _loaded_lms_model_ids(lms: str, *, env: dict[str, str]) -> set[str] | None:
    completed = subprocess.run(
        [lms, "ps", "--json"],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        return None
    try:
        payload = json.loads(completed.stdout or "[]")
    except ValueError:
        return None
    if not isinstance(payload, list):
        return None
    return {
        str(item.get("identifier") or item.get("modelKey"))
        for item in payload
        if isinstance(item, dict) and (item.get("identifier") or item.get("modelKey"))
    }


def _wait_for_loaded_lms_model(
    lms: str,
    *,
    env: dict[str, str],
    timeout_seconds: int,
) -> set[str]:
    deadline = time.monotonic() + timeout_seconds
    last_ids: set[str] = set()
    while time.monotonic() < deadline:
        ids = _loaded_lms_model_ids(lms, env=env)
        if ids is not None:
            last_ids = ids
            if INFERENCE_MODEL in ids:
                return ids
        time.sleep(2)
    raise RuntimeError(
        f"LM Studio model {INFERENCE_MODEL!r} was not loaded within {timeout_seconds}s; "
        f"loaded={sorted(last_ids)}"
    )


def _lms_binary() -> str:
    found = shutil.which("lms")
    if found:
        return found
    fallback = Path.home() / ".lmstudio" / "bin" / "lms"
    if fallback.is_file():
        return str(fallback)
    raise RuntimeError("LM Studio CLI `lms` is not installed or not on PATH")


def _checked(command: list[str], *, env: dict[str, str]) -> None:
    completed = subprocess.run(command, cwd=ROOT, env=env, check=False)
    if completed.returncode != 0:
        raise RuntimeError(f"command failed with exit {completed.returncode}: {' '.join(command)}")


def ensure_inference_ready(
    *,
    env: dict[str, str],
    model_ttl_seconds: int,
    timeout_seconds: int,
) -> dict:
    """Start local LM Studio when selected; remote providers need no bootstrap."""
    if INFERENCE_PROVIDER != "local":
        return {
            "provider": INFERENCE_PROVIDER,
            "model": INFERENCE_MODEL,
            "lm_studio_started": False,
        }

    lms = _lms_binary()
    ids = _model_ids()
    loaded_ids = _loaded_lms_model_ids(lms, env=env)
    server_started = False
    model_loaded = False

    if ids is None:
        daemon = subprocess.run([lms, "daemon", "status"], cwd=ROOT, env=env, check=False)
        if daemon.returncode != 0:
            _checked([lms, "daemon", "up"], env=env)

        parsed = urlparse(INFERENCE_BASE_URL)
        port = parsed.port or 1234
        server = subprocess.run([lms, "server", "status"], cwd=ROOT, env=env, check=False)
        if server.returncode != 0:
            _checked([lms, "server", "start", "--port", str(port)], env=env)
            server_started = True

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline and ids is None:
            time.sleep(2)
            ids = _model_ids()
        if ids is None:
            raise RuntimeError("LM Studio server did not expose /v1/models")

    if loaded_ids is None:
        loaded_ids = set()
    if INFERENCE_MODEL not in loaded_ids:
        _checked(
            [
                lms,
                "load",
                INFERENCE_MODEL,
                "--identifier",
                INFERENCE_MODEL,
                "--ttl",
                str(model_ttl_seconds),
                "--parallel",
                "2",
                "--yes",
            ],
            env=env,
        )
        model_loaded = True
        loaded_ids = _wait_for_loaded_lms_model(
            lms,
            env=env,
            timeout_seconds=timeout_seconds,
        )

    return {
        "provider": INFERENCE_PROVIDER,
        "model": INFERENCE_MODEL,
        "lm_studio_started": server_started,
        "model_loaded": model_loaded,
        "loaded_models": sorted(loaded_ids),
    }


def ensure_job_embedding_ready(
    *,
    env: dict[str, str],
    model_ttl_seconds: int,
    timeout_seconds: int,
) -> dict:
    """Start LM Studio and load the fixed local job-embedding model."""
    lms = _lms_binary()
    ids = _embedding_model_ids()
    loaded_ids = _loaded_lms_model_ids(lms, env=env)
    server_started = False
    model_loaded = False

    if ids is None:
        daemon = subprocess.run([lms, "daemon", "status"], cwd=ROOT, env=env, check=False)
        if daemon.returncode != 0:
            _checked([lms, "daemon", "up"], env=env)

        parsed = urlparse(JOB_EMBEDDING_BASE_URL)
        port = parsed.port or 1234
        server = subprocess.run([lms, "server", "status"], cwd=ROOT, env=env, check=False)
        if server.returncode != 0:
            _checked([lms, "server", "start", "--port", str(port)], env=env)
            server_started = True

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline and ids is None:
            time.sleep(2)
            ids = _embedding_model_ids()
        if ids is None:
            raise RuntimeError("LM Studio server did not expose the embeddings endpoint")

    if loaded_ids is None:
        loaded_ids = set()
    if JOB_EMBEDDING_MODEL not in loaded_ids:
        _checked(
            [
                lms,
                "load",
                JOB_EMBEDDING_MODEL,
                "--identifier",
                JOB_EMBEDDING_MODEL,
                "--ttl",
                str(model_ttl_seconds),
                "--yes",
            ],
            env=env,
        )
        model_loaded = True
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            loaded_ids = _loaded_lms_model_ids(lms, env=env) or set()
            if JOB_EMBEDDING_MODEL in loaded_ids:
                break
            time.sleep(2)
        else:
            raise RuntimeError(
                f"LM Studio embedding model {JOB_EMBEDDING_MODEL!r} was not loaded "
                f"within {timeout_seconds}s"
            )

    return {
        "provider": "local",
        "model": JOB_EMBEDDING_MODEL,
        "lm_studio_started": server_started,
        "model_loaded": model_loaded,
        "loaded_models": sorted(loaded_ids),
    }


def _unload_local_model(model_id: str, *, env: dict[str, str]) -> dict:
    try:
        lms = _lms_binary()
    except RuntimeError as exc:
        return {"model": model_id, "unloaded": False, "reason": str(exc)}

    completed = subprocess.run(
        [lms, "unload", model_id],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    return {
        "model": model_id,
        "unloaded": completed.returncode == 0,
        "returncode": completed.returncode,
    }


def unload_embedding_model(*, env: dict[str, str]) -> dict:
    """Free the embedding model's slot before the generative model is loaded.

    Best-effort by design: if the unload fails the cycle should still continue
    and let `ensure_inference_ready` try, because a failed unload is a worse
    reason to abandon a completed scrape than a tight memory fit is.
    """
    return _unload_local_model(JOB_EMBEDDING_MODEL, env=env)


def unload_inference_model(*, env: dict[str, str]) -> dict:
    """Release the generative model's unified RAM as soon as enrichment finishes
    instead of parking gigabytes resident until the next hourly TTL expiry."""
    if INFERENCE_PROVIDER != "local":
        return {"model": INFERENCE_MODEL, "unloaded": False, "reason": "remote_provider"}
    return _unload_local_model(INFERENCE_MODEL, env=env)


def _write_report(report: dict) -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = LOG_DIR / f"daily_cycle_{stamp}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


ENRICHMENT_MAX_RESTARTS = 5
ENRICHMENT_RESTART_WAIT_SECONDS = 60


def run_enrichment_stage(
    worker: list[str],
    *,
    env: dict[str, str],
    model_ttl_seconds: int,
    timeout_seconds: int,
    run=None,
    ensure=None,
    sleep=None,
    max_restarts: int = ENRICHMENT_MAX_RESTARTS,
) -> dict:
    """Run the enrichment drain, restarting it when local inference drops.

    The worker exits 4 on inference_unavailable on purpose: it pauses rather
    than burn the queue. Exit 5 means Supabase backend unavailability — never
    restart into a struggling database. Any other exit (busy=3, failure=1) stops.
    """
    run = run or _run
    ensure = ensure or ensure_inference_ready
    sleep = sleep or time.sleep
    restarts = 0
    while True:
        step = run(worker, env=env)
        if step["returncode"] != INFERENCE_UNAVAILABLE_EXIT or restarts >= max_restarts:
            break
        restarts += 1
        sleep(ENRICHMENT_RESTART_WAIT_SECONDS)
        try:
            ensure(env=env, model_ttl_seconds=model_ttl_seconds, timeout_seconds=timeout_seconds)
        except Exception as exc:
            step["restart_error"] = str(exc)
            break
    step["restarts"] = restarts
    return step


def run_inference_stages(
    report: dict,
    *,
    env: dict[str, str],
    embeddings: list[str],
    worker: list[str],
    model_ttl_seconds: int,
    timeout_seconds: int,
    peek: Callable[[], dict[str, bool]] | None = None,
    publish_active: Callable[[], bool] | None = None,
) -> str | None:
    """Queue-first gate -> embeddings -> explicit unload -> enrichment -> explicit unload.

    Shared by the full cycle and --inference-only (the laptop's hourly launchd
    run). When `peek` reports a stage has no due work, LM Studio is never
    touched for that stage. Both local models are unloaded as soon as their
    stage finishes so RAM stays free between runs.
    """
    def fail(step: str, message: str, error: str | None = None) -> str:
        report["status"] = "failed"
        report["failed_step"] = step
        if error:
            report["error"] = error
        return message

    if publish_active is not None and publish_active():
        report["status"] = "skipped_publish_active"
        return None

    work = {"embeddings_due": True, "enrichment_due": True}
    if peek is not None:
        try:
            work = peek()
        except Exception as exc:
            if _is_transient_backend_error(exc):
                report["status"] = "paused_backend_unavailable"
                report["error"] = str(exc)
                return None
            return fail("peek", "Daily cycle could not check pending inference queues", str(exc))
        report["pending"] = work
        if not work.get("embeddings_due") and not work.get("enrichment_due"):
            report["status"] = "idle"
            return None

    if work.get("embeddings_due"):
        try:
            report["steps"]["embedding_inference"] = ensure_job_embedding_ready(
                env=env, model_ttl_seconds=model_ttl_seconds, timeout_seconds=timeout_seconds,
            )
        except Exception as exc:
            return fail("embedding_inference", "Daily cycle could not start job embeddings", str(exc))

        try:
            report["steps"]["job_embeddings"] = _run(embeddings, env=env)
        finally:
            # Always free the embedding model slot, whether enrichment runs next
            # or this stage exited early.
            report["steps"]["embedding_unload"] = unload_embedding_model(env=env)

        embed_rc = report["steps"]["job_embeddings"]["returncode"]
        if embed_rc == BUSY_EXIT_CODE:
            report["status"] = "skipped_busy"
            return None
        if embed_rc == BACKEND_UNAVAILABLE_EXIT:
            report["status"] = "paused_backend_unavailable"
            return None
        if embed_rc != 0:
            return fail("job_embeddings", "Daily cycle failed during job embeddings")

    if work.get("enrichment_due"):
        try:
            report["steps"]["inference"] = ensure_inference_ready(
                env=env, model_ttl_seconds=model_ttl_seconds, timeout_seconds=timeout_seconds,
            )
        except Exception as exc:
            return fail("inference", "Daily cycle could not start inference", str(exc))

        try:
            report["steps"]["enrichment"] = run_enrichment_stage(
                worker, env=env, model_ttl_seconds=model_ttl_seconds, timeout_seconds=timeout_seconds,
            )
        finally:
            report["steps"]["inference_unload"] = unload_inference_model(env=env)

        enrich_rc = report["steps"]["enrichment"]["returncode"]
        if enrich_rc == BUSY_EXIT_CODE:
            report["status"] = "skipped_busy"
            return None
        if enrich_rc == BACKEND_UNAVAILABLE_EXIT:
            report["status"] = "paused_backend_unavailable"
            return None
        if enrich_rc != 0:
            return fail("enrichment", "Daily cycle failed during enrichment")

    report["status"] = "complete"
    return None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Poll, publish, embed jobs, start inference, and drain enrichment"
    )
    parser.add_argument("--scope", choices=["india", "global"], default="india")
    parser.add_argument("--company-cap", type=int, default=0,
                        help="Max jobs per company (default: 0 = unlimited).")
    parser.add_argument("--company", help="Run one company only")
    parser.add_argument("--max-messages", type=int, default=None)
    parser.add_argument("--max-embeddings", type=int, default=None)
    parser.add_argument("--max-stage-seconds", type=int, default=None)
    parser.add_argument("--model-ttl-seconds", type=int, default=3600)
    parser.add_argument("--inference-timeout-seconds", type=int, default=180)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--inference-only", action="store_true",
        help="Skip the poll; run embeddings and the enrichment drain (laptop hourly run)",
    )
    parser.add_argument(
        "--adaptive-budget", action="store_true",
        help="Apply IST daytime/overnight caps and Micro DB pacing automatically",
    )
    args = parser.parse_args()
    if args.company_cap < 0:
        parser.error("--company-cap cannot be negative")

    budget = select_drain_budget() if args.adaptive_budget else None
    max_messages = args.max_messages if args.max_messages is not None else (
        budget.max_messages if budget else 100000
    )
    max_embeddings = args.max_embeddings if args.max_embeddings is not None else (
        budget.max_embeddings if budget else 100000
    )
    max_stage_seconds = args.max_stage_seconds if args.max_stage_seconds is not None else (
        budget.max_stage_seconds if budget else None
    )
    if min(max_messages, max_embeddings, args.model_ttl_seconds) < 1:
        parser.error("max messages, max embeddings, and model TTL must be positive")

    poll, embeddings, worker = build_commands(
        python=sys.executable,
        scope=args.scope,
        company_cap=args.company_cap,
        company=args.company,
        max_messages=max_messages,
        max_embeddings=max_embeddings,
        embedding_batch_size=budget.embedding_batch_size if budget else 16,
        embedding_pause_seconds=budget.embedding_pause_seconds if budget else None,
        enrichment_pause_seconds=budget.enrichment_pause_seconds if budget else None,
        max_stage_seconds=max_stage_seconds,
    )
    if args.dry_run:
        print(json.dumps({
            "poll": poll,
            "embeddings": embeddings,
            "job_embedding_model": JOB_EMBEDDING_MODEL,
            "inference_provider": INFERENCE_PROVIDER,
            "inference_model": INFERENCE_MODEL,
            "worker": worker,
            "budget": budget.__dict__ if budget else None,
        }, indent=2))
        return

    env = dict(os.environ)
    env["ENRICH_FORCE_LLM"] = "1"
    report = {
        "status": "running",
        "started_at": datetime.now().astimezone().isoformat(),
        "steps": {},
    }
    if budget is not None:
        report["budget"] = budget.__dict__

    if not args.inference_only:
        report["steps"]["poll_publish"] = _run(poll, env=env)
        if report["steps"]["poll_publish"]["returncode"] != 0:
            report["status"] = "failed"
            report["failed_step"] = "poll_publish"
            path = _write_report(report)
            raise SystemExit(f"Daily cycle failed during polling; report: {path}")

    failure = run_inference_stages(
        report,
        env=env,
        embeddings=embeddings,
        worker=worker,
        model_ttl_seconds=args.model_ttl_seconds,
        timeout_seconds=args.inference_timeout_seconds,
        peek=peek_inference_work,
        publish_active=is_publish_active if args.inference_only else None,
    )
    report["finished_at"] = datetime.now().astimezone().isoformat()
    if report["status"] in ("idle", "skipped_publish_active"):
        print(f"Daily cycle {report['status']} (no models loaded)")
        return
    path = _write_report(report)
    if failure:
        raise SystemExit(f"{failure}; report: {path}")
    print(f"Daily cycle {report['status']}; report: {path}")

if __name__ == "__main__":
    main()
