"""CLI healthcheck script for the background RQ worker process."""

import sys

from app.workers.queue import get_active_worker_summary
from app.workers.redis_client import check_redis_connectivity


def main() -> int:
    redis_ok, _, redis_detail = check_redis_connectivity()
    if not redis_ok:
        print(f"UNHEALTHY: {redis_detail}", file=sys.stderr)
        return 1

    workers_ok, count, queues, worker_detail = get_active_worker_summary()
    if not workers_ok or count < 1:
        print(f"UNHEALTHY: {worker_detail}", file=sys.stderr)
        return 1

    print(f"HEALTHY: {worker_detail} (queues={','.join(queues)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
