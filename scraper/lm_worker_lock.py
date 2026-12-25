"""One local-inference worker at a time.

LM Studio holds a small number of models resident. When the embedding worker and
the enrichment worker run at once, loading one model evicts the other's, and both
sides then fail in ways that look like unrelated network faults — that is exactly
what happened on 2026-08-08, where the two workers running together produced
`nodename nor servname provided` and `Server disconnected` rather than anything
naming the real cause.

The workers are already safe to interrupt and re-run: their claims are token- and
attempt-guarded, so refusing to start is always cheaper than colliding.

This mirrors the flock daily_poll.py already uses to refuse overlapping polls.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
from pathlib import Path
from typing import Iterator

LOCK_DIR = Path(__file__).resolve().parent.parent / "logs"
LOCK_NAME = "lm_inference_worker.lock"
POLL_LOCK_NAME = "daily_poll.lock"
PUBLISH_LOCK_NAME = "publish_write.lock"

# Distinct worker exit codes so daily_cycle knows what actually happened:
#   3 = another local-inference worker holds the lock (quiet skip)
#   4 = local inference (LM Studio) unavailable / dropped (bounded reload)
#   5 = Supabase backend unavailable / stalled (pause immediately, zero retries)
BUSY_EXIT_CODE = 3
INFERENCE_UNAVAILABLE_EXIT = 4
BACKEND_UNAVAILABLE_EXIT = 5


class WorkerBusy(RuntimeError):
    """Another local-inference worker already holds the lock."""


@contextlib.contextmanager
def local_inference_lock(worker_name: str) -> Iterator[None]:
    """Hold the exclusive local-inference lock for the duration of the block.

    Raises WorkerBusy if another worker holds it. Never blocks: a queued second
    worker would sit idle holding a model slot hostage, which is the problem this
    exists to prevent.
    """
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = LOCK_DIR / LOCK_NAME
    handle = lock_path.open("w", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WorkerBusy(
                f"another local-inference worker holds {lock_path}; "
                f"{worker_name} is refusing to start so it cannot evict the "
                "other worker's model"
            ) from exc
        handle.write(f"{worker_name} pid={os.getpid()}\n")
        handle.flush()
        yield
    finally:
        with contextlib.suppress(Exception):
            fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


@contextlib.contextmanager
def publish_write_lock(owner: str = "csv_importer") -> Iterator[None]:
    """Mark an active local DB publish so inference drains stay out of its way.

    Uses a shared lock (`LOCK_SH`) so independent importers never deadlock each
    other (nor a parent `daily_poll` holding `daily_poll.lock`), while
    `is_publish_active()` probes with a non-blocking exclusive lock (`LOCK_EX`).
    """
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = LOCK_DIR / PUBLISH_LOCK_NAME
    handle = lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_SH)
        yield
    finally:
        with contextlib.suppress(Exception):
            fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def _lock_file_is_held(lock_path: Path) -> bool:
    if not lock_path.exists():
        return False
    try:
        handle = lock_path.open("r", encoding="utf-8")
    except OSError:
        return False
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        with contextlib.suppress(Exception):
            fcntl.flock(handle, fcntl.LOCK_UN)
        return False
    finally:
        handle.close()


def is_publish_active() -> bool:
    """True when a local daily_poll or csv_importer publish currently holds its lock."""
    return (
        _lock_file_is_held(LOCK_DIR / POLL_LOCK_NAME)
        or _lock_file_is_held(LOCK_DIR / PUBLISH_LOCK_NAME)
    )
