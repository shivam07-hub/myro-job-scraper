from __future__ import annotations

import daily_cycle


def test_build_commands_runs_poll_then_embeddings_then_worker() -> None:
    poll, embeddings, worker = daily_cycle.build_commands(
        python="python-test",
        scope="india",
        company_cap=250,
        company="Deepgram",
        max_messages=900,
        max_embeddings=800,
    )

    assert poll[:2] == ["python-test", str(daily_cycle.ROOT / "daily_poll.py")]
    assert poll[-2:] == ["--company", "Deepgram"]
    assert embeddings[:2] == [
        "python-test", str(daily_cycle.ROOT / "job_embedding_worker.py")
    ]
    assert embeddings[-1] == "800"
    assert worker[:2] == ["python-test", str(daily_cycle.ROOT / "enrichment_worker.py")]
    assert worker[-1] == "900"


def test_remote_open_weight_skips_lm_studio(monkeypatch) -> None:
    monkeypatch.setattr(daily_cycle, "INFERENCE_PROVIDER", "cloudflare_workers_ai")
    monkeypatch.setattr(daily_cycle, "INFERENCE_MODEL", "@cf/open-model")
    monkeypatch.setattr(
        daily_cycle,
        "_lms_binary",
        lambda: (_ for _ in ()).throw(AssertionError("must not inspect local LM Studio")),
    )

    result = daily_cycle.ensure_inference_ready(
        env={}, model_ttl_seconds=3600, timeout_seconds=1
    )

    assert result == {
        "provider": "cloudflare_workers_ai",
        "model": "@cf/open-model",
        "lm_studio_started": False,
    }


def test_loaded_local_model_needs_no_restart_or_reload(monkeypatch) -> None:
    monkeypatch.setattr(daily_cycle, "INFERENCE_PROVIDER", "local")
    monkeypatch.setattr(daily_cycle, "INFERENCE_MODEL", "google/gemma-3-4b")
    monkeypatch.setattr(daily_cycle, "_lms_binary", lambda: "/tmp/lms")
    monkeypatch.setattr(daily_cycle, "_model_ids", lambda: {"google/gemma-3-4b"})
    monkeypatch.setattr(
        daily_cycle,
        "_loaded_lms_model_ids",
        lambda *args, **kwargs: {"google/gemma-3-4b"},
    )
    monkeypatch.setattr(
        daily_cycle.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("no command expected")),
    )

    result = daily_cycle.ensure_inference_ready(
        env={}, model_ttl_seconds=3600, timeout_seconds=1
    )

    assert result["model_loaded"] is False
    assert result["loaded_models"] == ["google/gemma-3-4b"]


def test_downloaded_but_unloaded_local_model_is_loaded(monkeypatch) -> None:
    monkeypatch.setattr(daily_cycle, "INFERENCE_PROVIDER", "local")
    monkeypatch.setattr(daily_cycle, "INFERENCE_MODEL", "google/gemma-3-4b")
    monkeypatch.setattr(daily_cycle, "_lms_binary", lambda: "/tmp/lms")
    monkeypatch.setattr(daily_cycle, "_model_ids", lambda: {"google/gemma-3-4b"})
    monkeypatch.setattr(daily_cycle, "_loaded_lms_model_ids", lambda *args, **kwargs: set())
    commands: list[list[str]] = []
    monkeypatch.setattr(
        daily_cycle,
        "_checked",
        lambda command, **kwargs: commands.append(command),
    )
    monkeypatch.setattr(
        daily_cycle,
        "_wait_for_loaded_lms_model",
        lambda *args, **kwargs: {"google/gemma-3-4b"},
    )

    result = daily_cycle.ensure_inference_ready(
        env={}, model_ttl_seconds=3600, timeout_seconds=1
    )

    assert commands and commands[0][1:3] == ["load", "google/gemma-3-4b"]
    assert result["model_loaded"] is True
    assert result["loaded_models"] == ["google/gemma-3-4b"]


def test_loaded_embedding_model_needs_no_reload(monkeypatch) -> None:
    monkeypatch.setattr(
        daily_cycle,
        "JOB_EMBEDDING_MODEL",
        "text-embedding-nomic-embed-text-v1.5",
    )
    monkeypatch.setattr(daily_cycle, "_lms_binary", lambda: "/tmp/lms")
    monkeypatch.setattr(
        daily_cycle,
        "_embedding_model_ids",
        lambda: {"text-embedding-nomic-embed-text-v1.5"},
    )
    monkeypatch.setattr(
        daily_cycle,
        "_loaded_lms_model_ids",
        lambda *args, **kwargs: {"text-embedding-nomic-embed-text-v1.5"},
    )
    monkeypatch.setattr(
        daily_cycle.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("no command expected")),
    )

    result = daily_cycle.ensure_job_embedding_ready(
        env={}, model_ttl_seconds=3600, timeout_seconds=1
    )

    assert result["model_loaded"] is False
    assert result["loaded_models"] == ["text-embedding-nomic-embed-text-v1.5"]


# ── Enrichment supervisor (2026-10-01) ─────────────────────────────────────────
# LM Studio dropped its model two hours into a ~2.5-day drain. The worker
# pauses with exit 4 on inference_unavailable by design, expecting to be
# restarted; the cycle had no supervisor, so the whole drain stopped.


def _stage(monkeypatch, returncodes, *, ensure_error=None):
    calls = {"run": 0, "ensure": 0, "sleeps": []}
    codes = iter(returncodes)

    def run(command, *, env):
        calls["run"] += 1
        return {"command": command, "returncode": next(codes)}

    def ensure(*, env, model_ttl_seconds, timeout_seconds):
        calls["ensure"] += 1
        if ensure_error:
            raise ensure_error
        return {"model_loaded": True}

    step = daily_cycle.run_enrichment_stage(
        ["worker"], env={}, model_ttl_seconds=60, timeout_seconds=1,
        run=run, ensure=ensure, sleep=calls["sleeps"].append, max_restarts=3,
    )
    return step, calls


def test_enrichment_stage_restarts_after_inference_drops(monkeypatch) -> None:
    step, calls = _stage(monkeypatch, [4, 4, 0])

    assert step["returncode"] == 0
    assert step["restarts"] == 2
    assert calls["ensure"] == 2
    assert len(calls["sleeps"]) == 2


def test_enrichment_stage_gives_up_after_bounded_restarts(monkeypatch) -> None:
    step, calls = _stage(monkeypatch, [4, 4, 4, 4, 4])

    assert step["returncode"] == 4
    assert step["restarts"] == 3
    assert calls["run"] == 4


def test_enrichment_stage_does_not_restart_other_failures(monkeypatch) -> None:
    for code in (1, 3):
        step, calls = _stage(monkeypatch, [code])
        assert step["returncode"] == code
        assert calls["run"] == 1
        assert calls["ensure"] == 0


def test_enrichment_stage_stops_when_the_model_cannot_be_reloaded(monkeypatch) -> None:
    step, calls = _stage(monkeypatch, [4, 0], ensure_error=RuntimeError("model not loaded within 1s"))

    assert step["returncode"] == 4
    assert "model not loaded" in step["restart_error"]
    assert calls["run"] == 1


# ── Inference-only mode (decided 2026-10-03) ───────────────────────────────────
# Railway publishes; the laptop's hourly launchd agent runs only embeddings and
# enrichment. An hour that finds the previous drain still holding the
# one-worker lock (exit 3) is a skip, not a failure.


def _stages(monkeypatch, codes: dict[str, int]):
    ran: list[str] = []

    def run(command, *, env):
        name = "embeddings" if command == ["embed"] else "poll"
        ran.append(name)
        return {"command": command, "returncode": codes.get(name, 0)}

    def enrichment(worker, *, env, model_ttl_seconds, timeout_seconds):
        ran.append("enrichment")
        return {"command": worker, "returncode": codes.get("enrichment", 0), "restarts": 0}

    monkeypatch.setattr(daily_cycle, "_run", run)
    monkeypatch.setattr(daily_cycle, "run_enrichment_stage", enrichment)
    monkeypatch.setattr(daily_cycle, "ensure_job_embedding_ready", lambda **k: {"ok": True})
    monkeypatch.setattr(daily_cycle, "ensure_inference_ready", lambda **k: {"ok": True})
    monkeypatch.setattr(daily_cycle, "unload_embedding_model", lambda **k: {"unloaded": True})
    report = {"status": "running", "steps": {}}
    failure = daily_cycle.run_inference_stages(
        report, env={}, embeddings=["embed"], worker=["enrich"],
        model_ttl_seconds=60, timeout_seconds=1,
    )
    return report, failure, ran


def test_inference_stages_run_embeddings_then_enrichment(monkeypatch) -> None:
    report, failure, ran = _stages(monkeypatch, {})

    assert failure is None
    assert report["status"] == "complete"
    assert ran == ["embeddings", "enrichment"]


def test_busy_lock_is_a_quiet_skip_not_a_failure(monkeypatch) -> None:
    report, failure, ran = _stages(monkeypatch, {"embeddings": 3})

    assert failure is None
    assert report["status"] == "skipped_busy"
    assert ran == ["embeddings"]


def test_real_embedding_failure_still_fails(monkeypatch) -> None:
    report, failure, ran = _stages(monkeypatch, {"embeddings": 4})

    assert report["status"] == "failed"
    assert report["failed_step"] == "job_embeddings"
    assert "job embeddings" in failure


def test_inference_only_never_polls(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(daily_cycle, "_run", lambda command, *, env: calls.append("poll") or {"returncode": 0})
    monkeypatch.setattr(daily_cycle, "run_inference_stages", lambda report, **k: report.update(status="complete"))
    monkeypatch.setattr(daily_cycle, "_write_report", lambda report: "report.json")
    monkeypatch.setattr(daily_cycle.sys, "argv", ["daily_cycle.py", "--inference-only"])

    daily_cycle.main()

    assert calls == []


# ── Queue-first gate, adaptive budget, explicit unload & backend pause ─────────


def test_select_drain_budget_splits_ist_daytime_and_overnight() -> None:
    from datetime import datetime, timedelta, timezone

    ist = timezone(timedelta(hours=5, minutes=30))
    overnight = daily_cycle.select_drain_budget(datetime(2026, 12, 25, 2, 30, tzinfo=ist))
    daytime = daily_cycle.select_drain_budget(datetime(2026, 12, 25, 14, 0, tzinfo=ist))
    late_evening = daily_cycle.select_drain_budget(datetime(2026, 12, 25, 0, 30, tzinfo=ist))

    assert overnight.window == "overnight"
    assert overnight.max_embeddings == 640
    assert overnight.max_messages == 400
    assert overnight.embedding_batch_size == 16

    assert daytime.window == "daytime"
    assert daytime.max_embeddings == 128
    assert daytime.max_messages == 60
    assert late_evening.window == "daytime"


def test_idle_queues_never_load_any_lm_studio_model(monkeypatch) -> None:
    monkeypatch.setattr(
        daily_cycle,
        "ensure_job_embedding_ready",
        lambda **k: (_ for _ in ()).throw(AssertionError("must not load embedding model")),
    )
    monkeypatch.setattr(
        daily_cycle,
        "ensure_inference_ready",
        lambda **k: (_ for _ in ()).throw(AssertionError("must not load generative model")),
    )
    report = {"status": "running", "steps": {}}

    failure = daily_cycle.run_inference_stages(
        report,
        env={},
        embeddings=["embed"],
        worker=["enrich"],
        model_ttl_seconds=60,
        timeout_seconds=1,
        peek=lambda: {"embeddings_due": False, "enrichment_due": False},
        publish_active=lambda: False,
    )

    assert failure is None
    assert report["status"] == "idle"
    assert report["steps"] == {}


def test_active_publish_skips_before_peeking_or_loading_models(monkeypatch) -> None:
    monkeypatch.setattr(
        daily_cycle,
        "ensure_job_embedding_ready",
        lambda **k: (_ for _ in ()).throw(AssertionError("must not load models")),
    )
    report = {"status": "running", "steps": {}}

    failure = daily_cycle.run_inference_stages(
        report,
        env={},
        embeddings=["embed"],
        worker=["enrich"],
        model_ttl_seconds=60,
        timeout_seconds=1,
        peek=lambda: (_ for _ in ()).throw(AssertionError("must not query DB during publish")),
        publish_active=lambda: True,
    )

    assert failure is None
    assert report["status"] == "skipped_publish_active"


def test_only_the_stage_with_work_loads_and_unloads_its_model(monkeypatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(
        daily_cycle,
        "ensure_job_embedding_ready",
        lambda **k: (_ for _ in ()).throw(AssertionError("embeddings not due")),
    )
    monkeypatch.setattr(
        daily_cycle,
        "ensure_inference_ready",
        lambda **k: events.append("load_llm") or {"model_loaded": True},
    )
    monkeypatch.setattr(
        daily_cycle,
        "run_enrichment_stage",
        lambda *a, **k: events.append("run_llm") or {"returncode": 0, "restarts": 0},
    )
    monkeypatch.setattr(
        daily_cycle,
        "unload_inference_model",
        lambda **k: events.append("unload_llm") or {"unloaded": True},
    )
    report = {"status": "running", "steps": {}}

    failure = daily_cycle.run_inference_stages(
        report,
        env={},
        embeddings=["embed"],
        worker=["enrich"],
        model_ttl_seconds=60,
        timeout_seconds=1,
        peek=lambda: {"embeddings_due": False, "enrichment_due": True},
    )

    assert failure is None
    assert report["status"] == "complete"
    assert events == ["load_llm", "run_llm", "unload_llm"]


def test_backend_unavailable_exit_5_never_restarts_and_unloads_model(monkeypatch) -> None:
    step, calls = _stage(monkeypatch, [daily_cycle.BACKEND_UNAVAILABLE_EXIT])
    assert step["returncode"] == daily_cycle.BACKEND_UNAVAILABLE_EXIT
    assert calls["run"] == 1
    assert calls["ensure"] == 0

    unloaded: list[str] = []
    monkeypatch.setattr(daily_cycle, "ensure_job_embedding_ready", lambda **k: {"ok": True})
    monkeypatch.setattr(
        daily_cycle,
        "_run",
        lambda cmd, *, env: {"command": cmd, "returncode": daily_cycle.BACKEND_UNAVAILABLE_EXIT},
    )
    monkeypatch.setattr(
        daily_cycle,
        "unload_embedding_model",
        lambda **k: unloaded.append("embed") or {"unloaded": True},
    )
    monkeypatch.setattr(
        daily_cycle,
        "ensure_inference_ready",
        lambda **k: (_ for _ in ()).throw(AssertionError("must not start enrichment when DB is down")),
    )
    report = {"status": "running", "steps": {}}

    failure = daily_cycle.run_inference_stages(
        report,
        env={},
        embeddings=["embed"],
        worker=["enrich"],
        model_ttl_seconds=60,
        timeout_seconds=1,
        peek=lambda: {"embeddings_due": True, "enrichment_due": True},
    )

    assert failure is None
    assert report["status"] == "paused_backend_unavailable"
    assert unloaded == ["embed"]
