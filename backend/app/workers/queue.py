from collections.abc import Callable
from typing import Any

from rq import Queue, Worker

from app.core.config import get_settings
from app.workers.local_runner import get_local_job_runner
from app.workers.redis_client import get_redis_connection


def get_default_queue() -> Queue:
    """Return the primary RQ queue configured when TASK_QUEUE_MODE=redis."""
    settings = get_settings()
    connection = get_redis_connection()
    return Queue(
        name=settings.rq_default_queue,
        connection=connection,
        default_timeout=settings.rq_job_timeout,
    )


def enqueue_background_job(func: Callable[..., Any], *args: Any) -> str:
    """
    Dispatch a pipeline stage job using the configured TASK_QUEUE_MODE:
    - ``local`` (default): runs asynchronously in the in-process thread pool (no Redis required).
    - ``redis``: enqueues onto the configured Redis/RQ queue for external worker execution.
    """
    settings = get_settings()
    if settings.task_queue_mode == "local":
        return get_local_job_runner().submit(func, *args)

    queue = get_default_queue()
    job = queue.enqueue(
        func,
        *args,
        job_timeout=settings.rq_job_timeout,
        result_ttl=86400,
    )
    return str(job.id)


def get_active_worker_summary() -> tuple[bool, int, list[str], str]:
    """Inspect active background workers (in-process pool or Redis/RQ)."""
    settings = get_settings()
    if settings.task_queue_mode == "local":
        return get_local_job_runner().summary()

    connection = get_redis_connection(socket_connect_timeout=3.0, socket_timeout=3.0)
    try:
        workers = Worker.all(connection=connection)
        active_count = len(workers)
        queues = sorted(
            {queue.name for worker in workers for queue in worker.queues}
        ) or [settings.rq_default_queue]
        if active_count > 0:
            label = "worker" if active_count == 1 else "workers"
            return True, active_count, queues, f"{active_count} RQ {label} online"
        return False, 0, queues, "No active RQ workers registered in Redis"
    except Exception as exc:
        return (
            False,
            0,
            [settings.rq_default_queue],
            f"Unable to inspect RQ workers: {exc.__class__.__name__}",
        )
    finally:
        connection.close()
