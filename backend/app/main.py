from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
import time
import uuid

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import api_v1_router
from app.api.routes.health import router as root_health_router
from app.core.config import get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.core.storage import get_storage_manager
from app.database.init_db import init_db
from app.database.session import check_database_connectivity, dispose_engine
from app.rules.registry import get_rules_registry
from app.workers.local_runner import shutdown_local_job_runner
from app.workers.redis_client import check_redis_connectivity

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)

    storage_dirs = get_storage_manager().ensure_directories()
    db_ok, db_ms, db_detail = check_database_connectivity()
    if db_ok:
        init_db()
    redis_ok, redis_ms, redis_detail = check_redis_connectivity()
    rules_health = get_rules_registry().health_check()

    logger.info(
        "Application startup complete",
        extra={
            "app_name": settings.app_name,
            "version": settings.app_version,
            "environment": settings.app_env,
            "storage_directories": storage_dirs,
            "database_healthy": db_ok,
            "database_latency_ms": db_ms,
            "database_detail": db_detail,
            "redis_healthy": redis_ok,
            "redis_latency_ms": redis_ms,
            "redis_detail": redis_detail,
            "rules_engine_status": rules_health.status,
            "rules_loaded_competitions": rules_health.loaded_competitions,
            "rules_total": rules_health.total_rules,
            "rules_ambiguities": rules_health.total_ambiguities,
        },
    )
    try:
        yield
    finally:
        shutdown_local_job_runner(wait=False)
        dispose_engine()
        logger.info("Application shutdown complete")


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=(
            "Internal submission auditing platform for the Inter IIT Cultural Meet 9.0 "
            "Digital Arts Cup — Technology Students' Gymkhana, IIT Kharagpur."
        ),
        lifespan=lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_origin_regex=settings.cors_origin_regex or None,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    @application.middleware("http")
    async def request_logging_middleware(request: Request, call_next) -> Response:
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        request.state.request_id = request_id
        started = time.perf_counter()

        response = await call_next(request)

        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        response.headers["X-Request-ID"] = request_id
        logger.info(
            "HTTP request completed",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
            },
        )
        return response

    register_exception_handlers(application)

    # Unversioned root health endpoint + versioned /api/v1 router
    application.include_router(root_health_router)
    application.include_router(api_v1_router, prefix=settings.api_v1_prefix)

    return application


app = create_app()
