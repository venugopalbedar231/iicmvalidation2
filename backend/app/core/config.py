from functools import lru_cache
from pathlib import Path
from urllib.parse import quote_plus

from pydantic import AliasChoices, Field, computed_field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_STORAGE_ROOT = REPO_ROOT / "storage"


def _normalize_database_url(raw_url: str) -> str:
    url = raw_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg2://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url[len("postgresql://") :]
    if url.startswith("sqlite:///./"):
        rel = url[len("sqlite:///./") :]
        abs_path = (REPO_ROOT / rel).resolve()
        return f"sqlite:///{abs_path.as_posix()}"
    return url


class Settings(BaseSettings):
    """Centralized environment-driven configuration."""

    model_config = SettingsConfigDict(
        env_file=(str(REPO_ROOT / ".env"), ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = Field(default="TSG Inter IIT Submission Validator")
    app_env: str = Field(default="development")
    app_version: str = Field(default="0.1.0")
    log_level: str = Field(default="INFO")

    # API
    backend_host: str = Field(default="0.0.0.0")
    backend_port: int = Field(
        default=8000,
        validation_alias=AliasChoices("BACKEND_PORT", "PORT", "backend_port"),
    )
    api_v1_prefix: str = Field(default="/api/v1")
    # Comma-separated list of allowed browser origins
    cors_origins: str = Field(default="http://localhost:5173,http://127.0.0.1:5173")
    # Optional regex for dynamic preview origins (e.g. Vercel/Netlify preview URLs)
    cors_origin_regex: str | None = Field(default=None)

    # Database (DATABASE_URL takes precedence; defaults to local SQLite when unset)
    database_url_override: str | None = Field(default=None, alias="DATABASE_URL")
    postgres_user: str = Field(default="tsg_validator")
    postgres_password: str = Field(default="")
    postgres_db: str = Field(default="tsg_submission_validator")
    postgres_host: str = Field(default="")
    postgres_port: int = Field(default=5432)

    # Background Task Execution (local in-process worker pool OR external Redis + RQ)
    task_queue_mode: str = Field(default="local")  # local | redis
    local_worker_concurrency: int = Field(default=2, ge=1, le=8)

    # Optional Redis & RQ (used only when TASK_QUEUE_MODE=redis)
    redis_host: str = Field(default="localhost")
    redis_port: int = Field(default=6379)
    redis_db: int = Field(default=0)
    redis_url_override: str | None = Field(default=None, alias="REDIS_URL")
    rq_default_queue: str = Field(default="submissions")
    rq_job_timeout: int = Field(default=1800)

    # Storage (portable repo-relative default; override via STORAGE_ROOT)
    storage_root: Path = Field(default=DEFAULT_STORAGE_ROOT)
    storage_limit_mb: int = Field(default=5120, ge=64)

    # Optional native system binary overrides (auto-discovered on PATH when unset)
    ffmpeg_binary: str | None = Field(default=None)
    ffprobe_binary: str | None = Field(default=None)
    libreoffice_binary: str | None = Field(default=None)

    @field_validator("storage_root", mode="after")
    @classmethod
    def _resolve_storage_root(cls, value: Path) -> Path:
        if value.is_absolute():
            return value
        return (REPO_ROOT / value).resolve()

    @field_validator("task_queue_mode", mode="after")
    @classmethod
    def _normalize_task_queue_mode(cls, value: str) -> str:
        normalized = (value or "local").strip().lower()
        return normalized if normalized in ("local", "redis") else "local"

    # Stage 1 Ingestion, Archive Extraction & Conversion Limits
    max_upload_size_mb: int = Field(default=250, ge=1)
    max_extracted_size_mb: int = Field(default=1024, ge=1)
    max_file_count: int = Field(default=500, ge=1)
    max_archive_nesting_depth: int = Field(default=2, ge=0)
    max_decompression_ratio: float = Field(default=100.0, gt=1.0)
    nested_archive_policy: str = Field(default="extract_limited")
    conversion_timeout_seconds: int = Field(default=120, ge=5)
    jpeg_composite_background: str = Field(default="#FFFFFF")
    jpeg_quality: int = Field(default=95, ge=50, le=100)

    # Stage 2 Naming Convention Configuration
    iit_code: str = Field(default="47")
    temporary_iit_code: str = Field(default="37")
    iit_code_status: str = Field(default="confirmed")  # confirmed | temporary
    # Comma-separated competition_ids awaiting confirmed IIT code (established offline events)
    temporary_iit_code_competitions: str = Field(default="design_marathon")
    # Optional per-competition confirmed overrides: "photoshop_battle:47,design_marathon:52"
    competition_iit_codes: str = Field(default="")

    # Stage 2 Image Extraction & Filtering Configuration
    image_extraction_min_width: int = Field(default=32, ge=1)
    image_extraction_min_height: int = Field(default=32, ge=1)
    image_extraction_min_area: int = Field(default=1024, ge=1)
    image_extraction_max_aspect_ratio: float = Field(default=20.0, ge=1.0)
    image_extraction_max_per_file: int = Field(default=100, ge=1)
    image_extraction_extract_video_frames: bool = Field(default=False)
    image_near_duplicate_hamming_threshold: int = Field(default=6, ge=0, le=64)

    # Stage 2 Reverse Image Search Configuration
    reverse_image_search_provider: str = Field(
        default="copyseeker"
    )  # copyseeker | google_vision | tineye | none
    copyseeker_api_key: str | None = Field(default=None, repr=False)
    copyseeker_endpoint: str = Field(
        default="https://api.copyseeker.net/reverse-image-search"
    )
    google_vision_api_key: str | None = Field(default=None, repr=False)
    google_vision_endpoint: str = Field(
        default="https://vision.googleapis.com/v1/images:annotate"
    )
    tineye_api_key: str | None = Field(default=None, repr=False)
    tineye_endpoint: str = Field(default="https://api.tineye.com/rest/search/")
    reverse_image_search_timeout_seconds: float = Field(default=20.0, gt=0.0)
    reverse_image_search_max_retries: int = Field(default=2, ge=0, le=5)
    reverse_image_search_rate_limit_rps: float = Field(default=1.0, gt=0.0)
    reverse_image_search_high_confidence_threshold: float = Field(
        default=0.85, ge=0.0, le=1.0
    )
    reverse_image_search_max_primary_matches: int = Field(default=2, ge=1, le=5)
    reverse_image_search_validate_live_urls: bool = Field(default=False)
    reverse_image_search_verify_image_hash: bool = Field(default=False)

    # Stage 5 Multimodal AI-Generation Assessment Configuration
    ai_assessment_enabled: bool = Field(default=True)
    ai_assessment_auto_chain_after_stage2: bool = Field(default=True)
    ai_assessment_max_file_size_mb: int = Field(default=250, ge=1)
    ai_assessment_per_file_timeout_seconds: int = Field(default=60, ge=5)
    ai_assessment_max_concurrency: int = Field(default=2, ge=1, le=8)
    ai_assessment_video_max_frames: int = Field(default=12, ge=2, le=60)
    ai_assessment_video_frame_interval_seconds: float = Field(default=2.0, gt=0.1)
    ai_assessment_red_flag_threshold: float = Field(default=70.0, ge=0.0, le=100.0)
    # Privacy guard: external detection APIs are disabled by default and require explicit opt-in
    ai_assessment_external_enabled: bool = Field(default=False)
    ai_assessment_external_provider: str = Field(default="none")  # none | sightengine | hive | local_ml
    sightengine_api_user: str | None = Field(default=None)
    sightengine_api_secret: str | None = Field(default=None)
    hive_api_key: str | None = Field(default=None)
    ai_assessment_local_ml_endpoint: str | None = Field(default=None)
    ai_assessment_local_ml_model_name: str = Field(default="custom_local_image_detector")
    ai_assessment_local_ml_model_version: str = Field(default="1.0.0")
    ai_assessment_local_ml_calibrated: bool = Field(default=False)
    ai_assessment_detector_timeout_seconds: float = Field(default=20.0, gt=0.5)

    # Itch 6 Rule-Based Compliance Evaluation & Reporting Configuration
    compliance_evaluation_enabled: bool = Field(default=True)
    compliance_auto_chain_after_stage5: bool = Field(default=True)
    compliance_ai_red_flag_threshold: float = Field(default=70.0, ge=0.0, le=100.0)

    # Itch 7 Organizer Evidence Management Configuration
    evidence_max_upload_size_mb: int = Field(default=250, ge=1)
    evidence_max_pack_files: int = Field(default=200, ge=1)
    evidence_max_pack_extracted_mb: int = Field(default=512, ge=1)
    evidence_stock_dhash_threshold: int = Field(default=8, ge=0, le=64)
    evidence_default_event_name: str = Field(default="Inter IIT Cultural Meet 9.0")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ai_assessment_max_file_size_bytes(self) -> int:
        return self.ai_assessment_max_file_size_mb * 1024 * 1024

    @computed_field  # type: ignore[prop-decorator]
    @property
    def evidence_max_upload_size_bytes(self) -> int:
        return self.evidence_max_upload_size_mb * 1024 * 1024

    @computed_field  # type: ignore[prop-decorator]
    @property
    def evidence_max_pack_extracted_bytes(self) -> int:
        return self.evidence_max_pack_extracted_mb * 1024 * 1024

    @computed_field  # type: ignore[prop-decorator]
    @property
    def temporary_iit_code_competitions_set(self) -> set[str]:
        return {
            item.strip()
            for item in self.temporary_iit_code_competitions.split(",")
            if item.strip()
        }

    @computed_field  # type: ignore[prop-decorator]
    @property
    def competition_iit_codes_map(self) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for pair in self.competition_iit_codes.split(","):
            raw = pair.strip()
            if not raw or ":" not in raw:
                continue
            comp_id, code = raw.split(":", 1)
            comp_id = comp_id.strip()
            code = code.strip()
            if comp_id and code:
                mapping[comp_id] = code
        return mapping

    @computed_field  # type: ignore[prop-decorator]
    @property
    def max_upload_size_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024

    @computed_field  # type: ignore[prop-decorator]
    @property
    def max_extracted_size_bytes(self) -> int:
        return self.max_extracted_size_mb * 1024 * 1024

    @computed_field  # type: ignore[prop-decorator]
    @property
    def storage_limit_bytes(self) -> int:
        return self.storage_limit_mb * 1024 * 1024

    @computed_field  # type: ignore[prop-decorator]
    @property
    def cors_origins_list(self) -> list[str]:
        return [
            origin.strip()
            for origin in self.cors_origins.split(",")
            if origin.strip()
        ]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def database_url(self) -> str:
        if self.database_url_override and self.database_url_override.strip():
            return _normalize_database_url(self.database_url_override)
        if self.postgres_host and self.postgres_host.strip():
            encoded_user = quote_plus(self.postgres_user)
            encoded_password = quote_plus(self.postgres_password)
            return (
                f"postgresql+psycopg2://{encoded_user}:{encoded_password}"
                f"@{self.postgres_host.strip()}:{self.postgres_port}/{self.postgres_db}"
            )
        sqlite_path = (self.storage_root / "validator.db").resolve()
        return f"sqlite:///{sqlite_path.as_posix()}"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def redis_url(self) -> str:
        if self.redis_url_override and self.redis_url_override.strip():
            return self.redis_url_override.strip()
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
