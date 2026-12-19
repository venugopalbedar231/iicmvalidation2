"""In-process thread-pool background job runner for non-Docker / Redis-free deployments."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
import logging
import threading
from typing import Any
import uuid

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_current_local_job_id: ContextVar[str | None] = ContextVar("tsg_local_job_id", default=None)


def get_current_local_job_id() -> str | None:
    """Return the active job ID when executing inside the in-process background runner."""
    return _current_local_job_id.get()


class LocalJobRunner:
    """Thread-pool background job executor replacing Redis/RQ for single-service deployments."""

    def __init__(self, max_workers: int = 2) -> None:
        self.max_workers = max(1, int(max_workers))
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._active_jobs: set[str] = set()

    def _ensure_executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self.max_workers,
                    thread_name_prefix="tsg-bg-worker",
                )
            return self._executor

    def submit(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> str:
        job_id = f"local_{uuid.uuid4().hex[:12]}"
        executor = self._ensure_executor()
        with self._lock:
            self._active_jobs.add(job_id)

        def _wrapped() -> Any:
            token = _current_local_job_id.set(job_id)
            try:
                return func(*args, **kwargs)
            except Exception:
                logger.exception(
                    "In-process background job failed",
                    extra={"job_id": job_id, "task": getattr(func, "__name__", str(func))},
                )
                raise
            finally:
                _current_local_job_id.reset(token)
                with self._lock:
                    self._active_jobs.discard(job_id)

        executor.submit(_wrapped)
        return job_id

    def summary(self) -> tuple[bool, int, list[str], str]:
        with self._lock:
            running = len(self._active_jobs)
        label = "thread" if self.max_workers == 1 else "threads"
        detail = (
            f"In-process background worker pool online "
            f"({self.max_workers} {label}, {running} active)"
        )
        return True, self.max_workers, ["local-background"], detail

    def shutdown(self, *, wait: bool = False) -> None:
        with self._lock:
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=False)


_runner_lock = threading.Lock()
_runner_instance: LocalJobRunner | None = None


def get_local_job_runner() -> LocalJobRunner:
    global _runner_instance
    with _runner_lock:
        if _runner_instance is None:
            settings = get_settings()
            _runner_instance = LocalJobRunner(max_workers=settings.local_worker_concurrency)
        return _runner_instance


def shutdown_local_job_runner(*, wait: bool = False) -> None:
    global _runner_instance
    with _runner_lock:
        runner = _runner_instance
        _runner_instance = None
    if runner is not None:
        runner.shutdown(wait=wait)
