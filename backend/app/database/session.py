from collections.abc import Generator
from pathlib import Path
import time

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings


def _build_engine(database_url: str) -> Engine:
    if database_url.startswith("sqlite"):
        # Ensure parent directory exists for file-backed SQLite databases
        if database_url.startswith("sqlite:///") and not database_url.endswith(":memory:"):
            raw_path = database_url[len("sqlite:///") :]
            if raw_path:
                Path(raw_path).parent.mkdir(parents=True, exist_ok=True)

        sqlite_engine = create_engine(
            database_url,
            connect_args={"check_same_thread": False, "timeout": 30},
            future=True,
        )

        @event.listens_for(sqlite_engine, "connect")
        def _configure_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=30000")
            finally:
                cursor.close()

        return sqlite_engine

    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
        future=True,
    )


settings = get_settings()
engine: Engine = _build_engine(settings.database_url)

SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
    class_=Session,
)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a scoped SQLAlchemy session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def check_database_connectivity() -> tuple[bool, float, str]:
    """Execute a lightweight connectivity check against the configured database."""
    dialect_label = "SQLite" if engine.dialect.name == "sqlite" else "PostgreSQL"
    started = time.perf_counter()
    try:
        with engine.connect() as connection:
            result = connection.execute(text("SELECT 1")).scalar_one()
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        if result == 1:
            return True, latency_ms, f"{dialect_label} connection verified"
        return False, latency_ms, f"Unexpected {dialect_label} probe response"
    except Exception as exc:
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        return False, latency_ms, f"{dialect_label} connection failed: {exc.__class__.__name__}"


def dispose_engine() -> None:
    """Cleanly release all pooled database connections on shutdown."""
    engine.dispose()
