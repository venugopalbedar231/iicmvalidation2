import time

import redis

from app.core.config import get_settings


def get_redis_connection(
    *,
    socket_connect_timeout: float | None = 3.0,
    socket_timeout: float | None = None,
) -> redis.Redis:
    """
    Create a Redis connection compatible with RQ (binary responses preserved).

    Leave ``socket_timeout=None`` for long-lived RQ worker connections that issue
    blocking BLPOP commands; pass a short timeout for API health probes.
    """
    settings = get_settings()
    return redis.from_url(
        settings.redis_url,
        socket_connect_timeout=socket_connect_timeout,
        socket_timeout=socket_timeout,
    )


def check_redis_connectivity() -> tuple[bool, float, str]:
    """Execute a lightweight Redis PING probe (or report local queue mode when Redis is unused)."""
    settings = get_settings()
    if settings.task_queue_mode == "local":
        return True, 0.0, "Not required (TASK_QUEUE_MODE=local in-process worker)"

    started = time.perf_counter()
    conn = get_redis_connection(socket_connect_timeout=3.0, socket_timeout=3.0)
    try:
        pong = conn.ping()
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        if pong:
            return True, latency_ms, "Redis PING succeeded"
        return False, latency_ms, "Redis did not respond to PING"
    except Exception as exc:
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        return False, latency_ms, f"Redis connection failed: {exc.__class__.__name__}"
    finally:
        conn.close()
