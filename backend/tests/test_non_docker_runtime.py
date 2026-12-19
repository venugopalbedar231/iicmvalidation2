from pathlib import Path
import threading

from app.core.binaries import (
    resolve_ffmpeg_binary,
    resolve_ffprobe_binary,
    resolve_libreoffice_binary,
)
from app.core.config import REPO_ROOT, Settings
from app.workers.local_runner import LocalJobRunner, get_current_local_job_id
from app.workers.queue import get_active_worker_summary
from app.workers.redis_client import check_redis_connectivity


def test_settings_defaults_are_docker_free(monkeypatch) -> None:
    for key in (
        "STORAGE_ROOT",
        "DATABASE_URL",
        "POSTGRES_HOST",
        "REDIS_HOST",
        "TASK_QUEUE_MODE",
        "BACKEND_PORT",
        "PORT",
    ):
        monkeypatch.delenv(key, raising=False)

    cfg = Settings(_env_file=None)
    assert cfg.storage_root == (REPO_ROOT / "storage").resolve()
    assert str(cfg.storage_root) != "/app/storage"
    assert cfg.task_queue_mode == "local"
    assert cfg.redis_host == "localhost"
    assert cfg.database_url.startswith("sqlite:///")
    assert cfg.database_url.endswith("/storage/validator.db")


def test_settings_normalizes_hosted_postgres_and_port(monkeypatch) -> None:
    monkeypatch.setenv("PORT", "9090")
    monkeypatch.delenv("BACKEND_PORT", raising=False)

    cfg = Settings(
        _env_file=None,
        DATABASE_URL="postgres://user:pass@db.neon.tech:5432/neondb?sslmode=require",
        STORAGE_ROOT="./storage",
    )
    assert cfg.database_url.startswith("postgresql+psycopg2://user:pass@db.neon.tech:5432/neondb")
    assert cfg.backend_port == 9090
    assert cfg.storage_root == (REPO_ROOT / "storage").resolve()


def test_local_job_runner_executes_async_with_job_id() -> None:
    runner = LocalJobRunner(max_workers=1)
    done = threading.Event()
    observed: dict[str, str | None] = {}

    def _sample_task(label: str) -> str:
        observed["label"] = label
        observed["job_id"] = get_current_local_job_id()
        done.set()
        return label

    try:
        submitted_id = runner.submit(_sample_task, "stage1_check")
        assert submitted_id.startswith("local_")
        assert done.wait(timeout=5.0), "Background task did not finish within 5s"
        assert observed["label"] == "stage1_check"
        assert observed["job_id"] == submitted_id

        ok, count, queues, detail = runner.summary()
        assert ok is True
        assert count == 1
        assert queues == ["local-background"]
        assert "In-process" in detail
    finally:
        runner.shutdown(wait=True)


def test_local_queue_mode_health_checks_require_no_redis(monkeypatch) -> None:
    local_cfg = Settings(_env_file=None, TASK_QUEUE_MODE="local", LOCAL_WORKER_CONCURRENCY=2)
    monkeypatch.setattr("app.workers.redis_client.get_settings", lambda: local_cfg)
    monkeypatch.setattr("app.workers.queue.get_settings", lambda: local_cfg)

    redis_ok, latency_ms, redis_detail = check_redis_connectivity()
    assert redis_ok is True
    assert latency_ms == 0.0
    assert "TASK_QUEUE_MODE=local" in redis_detail

    worker_ok, worker_count, queues, _ = get_active_worker_summary()
    assert worker_ok is True
    assert worker_count >= 1
    assert queues == ["local-background"]


def test_binary_resolution_respects_explicit_override(tmp_path: Path, monkeypatch) -> None:
    fake_bin = tmp_path / "custom_ffmpeg"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    monkeypatch.setenv("FFMPEG_BINARY", str(fake_bin))
    monkeypatch.setenv("FFPROBE_BINARY", str(fake_bin))
    monkeypatch.setenv("LIBREOFFICE_BINARY", str(fake_bin))
    cfg = Settings(_env_file=None)

    assert resolve_ffmpeg_binary(cfg) == str(fake_bin)
    assert resolve_ffprobe_binary(cfg) == str(fake_bin)
    assert resolve_libreoffice_binary(cfg) == str(fake_bin)


def test_cors_origin_regex_allows_vercel_and_netlify_previews(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from app.core.config import get_settings
    from app.main import create_app

    monkeypatch.setenv(
        "CORS_ORIGIN_REGEX",
        r"^https://.*\.(vercel\.app|netlify\.app)$",
    )
    get_settings.cache_clear()
    try:
        app = create_app()
        client = TestClient(app)
        resp = client.options(
            "/api/v1/health",
            headers={
                "Origin": "https://iicm-preview-123.vercel.app",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp.status_code == 200
        assert resp.headers.get("access-control-allow-origin") == "https://iicm-preview-123.vercel.app"

        resp_netlify = client.options(
            "/api/v1/health",
            headers={
                "Origin": "https://deploy-preview-7--iicm.netlify.app",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp_netlify.status_code == 200
        assert (
            resp_netlify.headers.get("access-control-allow-origin")
            == "https://deploy-preview-7--iicm.netlify.app"
        )
    finally:
        get_settings.cache_clear()
