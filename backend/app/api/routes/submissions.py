from collections import Counter
from datetime import datetime, timezone
import logging
import shutil
import uuid

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import (
    SubmissionFileNotFoundError,
    SubmissionNotFoundError,
    SubmissionNotReadyError,
    SubmissionValidationError,
)
from app.core.storage import StorageManager, get_storage_manager
from app.database.session import get_db
from app.models.stage2 import (
    ExtractedImage,
    FileRenameOperation,
    ImageSourceCandidate,
    ImageSourceSearchJob,
    Stage2Run,
    Stage2Status,
)
from app.models.submission import (
    DetectionStatus,
    FileOperation,
    FileProcessingOutcome,
    ProcessingEvent,
    Submission,
    SubmissionFile,
    SubmissionStatus,
)
from app.processing.ingestion.upload_handler import save_uploaded_submission
from app.processing.stage1.manifest import write_processed_download_archive
from app.processing.stage2.manifest import write_stage2_download_archive
from app.rules.registry import RulesRegistry, get_rules_registry
from app.schemas.submission import (
    FileOperationSchema,
    ProcessingEventSchema,
    Stage1Counts,
    Stage1SummaryResponse,
    SubmissionCreateResponse,
    SubmissionFileDetailResponse,
    SubmissionFileSchema,
    SubmissionFilesResponse,
    SubmissionListResponse,
    SubmissionOperationsResponse,
    SubmissionProgressResponse,
    SubmissionSchema,
)
from app.workers.queue import enqueue_background_job
from app.workers.tasks import run_stage1_submission_job

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/submissions", tags=["Submissions"])


def enqueue_stage1_job(submission_id: str) -> str:
    """Enqueue a Stage 1 processing job and return its job ID."""
    return enqueue_background_job(run_stage1_submission_job, submission_id)


def _get_submission_or_404(db: Session, submission_id: str) -> Submission:
    submission = db.get(Submission, submission_id)
    if submission is None:
        raise SubmissionNotFoundError(submission_id)
    return submission


def _compute_stage_progress(submission: Submission) -> tuple[float, dict[str, str]]:
    st = submission.status
    stages = {
        "extraction": "pending",
        "inventory": "pending",
        "inspection": "pending",
        "conversion": "pending",
        "validation": "pending",
    }

    if st in (SubmissionStatus.UPLOADING.value, SubmissionStatus.QUEUED.value):
        return 5.0 if st == SubmissionStatus.QUEUED.value else 2.0, stages

    if st == SubmissionStatus.EXTRACTING.value:
        stages["extraction"] = "in_progress"
        return 15.0, stages

    if st == SubmissionStatus.INSPECTING.value:
        stages["extraction"] = "completed"
        stages["inventory"] = "in_progress"
        stages["inspection"] = "in_progress"
        return 35.0, stages

    if st == SubmissionStatus.CONVERTING.value:
        stages["extraction"] = "completed"
        stages["inventory"] = "completed"
        stages["inspection"] = "completed"
        stages["conversion"] = "in_progress"
        total = max(submission.total_files, 1)
        fraction = min(submission.processed_files / total, 1.0)
        pct = round(40.0 + fraction * 50.0, 1)
        return pct, stages

    if st == SubmissionStatus.VALIDATING.value:
        stages["extraction"] = "completed"
        stages["inventory"] = "completed"
        stages["inspection"] = "completed"
        stages["conversion"] = "completed"
        stages["validation"] = "in_progress"
        return 95.0, stages

    if st in (
        SubmissionStatus.COMPLETED.value,
        SubmissionStatus.COMPLETED_WITH_WARNINGS.value,
    ):
        for key in stages:
            stages[key] = "completed"
        return 100.0, stages

    if st == SubmissionStatus.FAILED.value:
        if submission.total_files == 0:
            stages["extraction"] = "failed"
        elif submission.processed_files == 0:
            stages["extraction"] = "completed"
            stages["inspection"] = "failed"
        else:
            stages["extraction"] = "completed"
            stages["inventory"] = "completed"
            stages["inspection"] = "completed"
            stages["conversion"] = "failed"
        return 100.0, stages

    return 0.0, stages


@router.post(
    "",
    response_model=SubmissionCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload a submission package and start Stage 1 audit",
    description=(
        "Ingests a ZIP archive, multiple files, or folder upload into isolated original storage, "
        "creates a tracked PostgreSQL submission record, and enqueues Stage 1 processing on RQ."
    ),
)
async def create_submission(
    competition_id: str = Form(..., description="Canonical competition_id from /api/v1/competitions"),
    files: list[UploadFile] = File(..., description="ZIP archive or one or more submission files"),
    relative_paths: list[str] | None = Form(
        default=None,
        description="Optional relative paths preserving folder structure for multi-file/folder uploads",
    ),
    db: Session = Depends(get_db),
    rules_registry: RulesRegistry = Depends(get_rules_registry),
    storage: StorageManager = Depends(get_storage_manager),
) -> SubmissionCreateResponse:
    # Validate competition strictly against centralized RulesRegistry (404 if unknown)
    comp_config = rules_registry.get_competition(competition_id)
    settings = get_settings()

    submission_id = f"sub_{uuid.uuid4().hex[:16]}"
    try:
        save_result = await save_uploaded_submission(
            submission_id=submission_id,
            files=files,
            relative_paths=relative_paths,
            storage=storage,
            settings=settings,
        )
    except Exception:
        # Clean up partially created empty directories on upload rejection
        for path in (
            storage.submission_original_dir(submission_id).parent,
            storage.submission_stage1_dir(submission_id).parent,
            storage.submission_reports_dir(submission_id),
            storage.submission_temp_dir(submission_id),
        ):
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
        raise

    original_dir = storage.submission_original_dir(submission_id)
    stage1_dir = storage.submission_stage1_dir(submission_id)

    now = datetime.now(timezone.utc)
    submission = Submission(
        id=submission_id,
        competition_id=comp_config.competition_id,
        competition_name=comp_config.display_name,
        original_filename=save_result.original_filename,
        upload_mode=save_result.upload_mode.value,
        status=SubmissionStatus.QUEUED.value,
        current_stage="stage1",
        current_operation="Queued for Stage 1 worker processing",
        total_files=len(save_result.saved_files) if save_result.upload_mode.value != "zip" else 0,
        total_size_bytes=save_result.total_size_bytes,
        original_storage_path=str(original_dir.relative_to(storage.root).as_posix()),
        processed_storage_path=str(stage1_dir.relative_to(storage.root).as_posix()),
        metadata_json={
            "upload_saved_count": len(save_result.saved_files),
            "upload_duplicate_renames": save_result.duplicate_renames,
        },
        uploaded_at=now,
    )
    db.add(submission)
    db.add(
        ProcessingEvent(
            submission_id=submission.id,
            stage="stage1",
            event_type="submission_created",
            level="info",
            message=(
                f"Uploaded '{save_result.original_filename}' ({save_result.upload_mode.value}, "
                f"{save_result.total_size_bytes} bytes) for {comp_config.display_name}."
            ),
            details_json={
                "upload_mode": save_result.upload_mode.value,
                "saved_file_count": len(save_result.saved_files),
                "duplicate_renames": save_result.duplicate_renames,
            },
        )
    )
    db.commit()

    # Enqueue background RQ job
    try:
        job_id = enqueue_stage1_job(submission.id)
    except Exception as exc:
        logger.exception(
            "Failed to enqueue Stage 1 job in Redis/RQ",
            extra={"submission_id": submission.id},
        )
        submission.status = SubmissionStatus.FAILED.value
        submission.error_message = f"Failed to enqueue background Stage 1 job: {exc.__class__.__name__}"
        submission.current_operation = "Queue error"
        db.add(
            ProcessingEvent(
                submission_id=submission.id,
                stage="stage1",
                event_type="job_enqueue_failed",
                level="error",
                message=submission.error_message,
            )
        )
        db.commit()
        raise SubmissionValidationError(
            "Submission was saved, but background processing queue is unavailable.",
            status_code=503,
            error_code="queue_unavailable",
            details={"submission_id": submission.id},
        ) from exc

    submission.job_id = job_id
    db.add(
        ProcessingEvent(
            submission_id=submission.id,
            stage="stage1",
            event_type="job_enqueued",
            level="info",
            message=f"Enqueued Stage 1 RQ job '{job_id}'.",
            details_json={"job_id": job_id},
        )
    )
    db.commit()
    db.refresh(submission)

    return SubmissionCreateResponse(
        submission=SubmissionSchema.model_validate(submission),
        job_id=job_id,
        message="Submission uploaded and queued for Stage 1 format validation.",
    )


@router.get(
    "",
    response_model=SubmissionListResponse,
    summary="List recent submissions",
    description="Returns recent submissions ordered by upload timestamp descending.",
)
def list_submissions(
    competition_id: str | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    db: Session = Depends(get_db),
) -> SubmissionListResponse:
    stmt = select(Submission).order_by(Submission.uploaded_at.desc()).limit(limit)
    if competition_id:
        stmt = stmt.where(Submission.competition_id == competition_id)
    rows = list(db.scalars(stmt).all())
    return SubmissionListResponse(
        total=len(rows),
        submissions=[SubmissionSchema.model_validate(row) for row in rows],
    )


@router.get(
    "/{submission_id}",
    response_model=SubmissionSchema,
    summary="Retrieve submission details and processing status",
)
def get_submission(
    submission_id: str,
    db: Session = Depends(get_db),
) -> SubmissionSchema:
    submission = _get_submission_or_404(db, submission_id)
    return SubmissionSchema.model_validate(submission)


@router.get(
    "/{submission_id}/progress",
    response_model=SubmissionProgressResponse,
    summary="Retrieve live Stage 1 processing progress",
)
def get_submission_progress(
    submission_id: str,
    db: Session = Depends(get_db),
) -> SubmissionProgressResponse:
    submission = _get_submission_or_404(db, submission_id)
    percentage, stages = _compute_stage_progress(submission)
    return SubmissionProgressResponse(
        submission_id=submission.id,
        competition_id=submission.competition_id,
        status=submission.status,
        current_stage=submission.current_stage,
        current_operation=submission.current_operation,
        job_id=submission.job_id,
        total_files=submission.total_files,
        processed_files=submission.processed_files,
        compliant_files=submission.compliant_files,
        successful_conversions=submission.converted_files,
        failed_conversions=submission.failed_conversions,
        manual_review_files=submission.manual_review_files,
        unspecified_files=submission.unspecified_files,
        ignored_os_files=submission.ignored_os_files,
        percentage_completion=percentage,
        error_message=submission.error_message,
        stages=stages,
        updated_at=submission.updated_at,
    )


@router.get(
    "/{submission_id}/files",
    response_model=SubmissionFilesResponse,
    summary="List complete Stage 1 file inventory for a submission",
)
def list_submission_files(
    submission_id: str,
    db: Session = Depends(get_db),
) -> SubmissionFilesResponse:
    _get_submission_or_404(db, submission_id)
    stmt = (
        select(SubmissionFile)
        .where(SubmissionFile.submission_id == submission_id)
        .order_by(SubmissionFile.original_path.asc())
    )
    files = list(db.scalars(stmt).all())
    return SubmissionFilesResponse(
        submission_id=submission_id,
        total=len(files),
        files=[SubmissionFileSchema.model_validate(f) for f in files],
    )


@router.get(
    "/{submission_id}/files/{file_id}",
    response_model=SubmissionFileDetailResponse,
    summary="Retrieve inspection and conversion history for an individual file",
)
def get_submission_file_detail(
    submission_id: str,
    file_id: str,
    db: Session = Depends(get_db),
) -> SubmissionFileDetailResponse:
    _get_submission_or_404(db, submission_id)
    file_rec = db.get(SubmissionFile, file_id)
    if file_rec is None or file_rec.submission_id != submission_id:
        raise SubmissionFileNotFoundError(submission_id, file_id)

    ops_stmt = (
        select(FileOperation)
        .where(
            FileOperation.submission_id == submission_id,
            FileOperation.file_id == file_id,
        )
        .order_by(FileOperation.created_at.asc())
    )
    ops = list(db.scalars(ops_stmt).all())
    return SubmissionFileDetailResponse(
        file=SubmissionFileSchema.model_validate(file_rec),
        operations=[FileOperationSchema.model_validate(op) for op in ops],
    )


@router.get(
    "/{submission_id}/operations",
    response_model=SubmissionOperationsResponse,
    summary="List all recorded file operations for a submission",
)
def list_submission_operations(
    submission_id: str,
    db: Session = Depends(get_db),
) -> SubmissionOperationsResponse:
    _get_submission_or_404(db, submission_id)
    stmt = (
        select(FileOperation)
        .where(FileOperation.submission_id == submission_id)
        .order_by(FileOperation.created_at.asc())
    )
    ops = list(db.scalars(stmt).all())
    return SubmissionOperationsResponse(
        submission_id=submission_id,
        total=len(ops),
        operations=[FileOperationSchema.model_validate(op) for op in ops],
    )


@router.get(
    "/{submission_id}/stage1",
    response_model=Stage1SummaryResponse,
    summary="Retrieve complete Stage 1 validation summary",
)
def get_stage1_summary(
    submission_id: str,
    db: Session = Depends(get_db),
) -> Stage1SummaryResponse:
    submission = _get_submission_or_404(db, submission_id)

    files = list(
        db.scalars(
            select(SubmissionFile)
            .where(SubmissionFile.submission_id == submission_id)
            .order_by(SubmissionFile.original_path.asc())
        ).all()
    )
    events = list(
        db.scalars(
            select(ProcessingEvent)
            .where(ProcessingEvent.submission_id == submission_id)
            .order_by(ProcessingEvent.created_at.asc())
        ).all()
    )

    outcome_counter: Counter[str] = Counter()
    mismatch_count = 0
    prohibited_count = 0
    corrupted_count = 0
    included_count = 0

    for f in files:
        outcome_counter[f.processing_status] += 1
        if f.detection_status == DetectionStatus.EXTENSION_MISMATCH.value:
            mismatch_count += 1
        if f.processing_status == FileProcessingOutcome.EXPLICITLY_PROHIBITED.value:
            prohibited_count += 1
        if f.detection_status == DetectionStatus.CORRUPTED.value:
            corrupted_count += 1
        if f.included_in_download:
            included_count += 1

    download_ready = submission.status in (
        SubmissionStatus.COMPLETED.value,
        SubmissionStatus.COMPLETED_WITH_WARNINGS.value,
    )

    counts = Stage1Counts(
        total_files_inspected=len(files),
        compliant_files=submission.compliant_files,
        converted_files=submission.converted_files,
        failed_conversions=submission.failed_conversions,
        unspecified_files=submission.unspecified_files,
        manual_review_files=submission.manual_review_files,
        mismatch_files=mismatch_count,
        prohibited_files=prohibited_count,
        corrupted_files=corrupted_count,
        ignored_os_files=submission.ignored_os_files,
        included_in_download=included_count,
    )

    latest_stage2 = db.scalars(
        select(Stage2Run)
        .where(Stage2Run.submission_id == submission_id)
        .order_by(Stage2Run.run_number.desc())
        .limit(1)
    ).first()
    if latest_stage2 is not None:
        stage2_status = latest_stage2.status
    elif submission.status == SubmissionStatus.FAILED.value:
        stage2_status = "skipped"
    elif download_ready:
        stage2_status = Stage2Status.QUEUED.value
    else:
        stage2_status = Stage2Status.PENDING.value

    return Stage1SummaryResponse(
        submission=SubmissionSchema.model_validate(submission),
        counts=counts,
        outcome_breakdown=dict(outcome_counter),
        download_ready=download_ready,
        stage2_status=stage2_status,
        stage3_status="forthcoming",
        files=[SubmissionFileSchema.model_validate(f) for f in files],
        events=[ProcessingEventSchema.model_validate(e) for e in events],
    )


@router.get(
    "/{submission_id}/download",
    summary="Download processed submission ZIP archive with manifest (Stage 2 renamed when complete)",
)
def download_processed_submission(
    submission_id: str,
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
) -> FileResponse:
    submission = _get_submission_or_404(db, submission_id)
    if submission.status not in (
        SubmissionStatus.COMPLETED.value,
        SubmissionStatus.COMPLETED_WITH_WARNINGS.value,
    ):
        raise SubmissionNotReadyError(submission.id, submission.status)

    files = list(
        db.scalars(
            select(SubmissionFile)
            .where(SubmissionFile.submission_id == submission_id)
            .order_by(SubmissionFile.original_path.asc())
        ).all()
    )

    latest_stage2 = db.scalars(
        select(Stage2Run)
        .where(Stage2Run.submission_id == submission_id)
        .order_by(Stage2Run.run_number.desc())
        .limit(1)
    ).first()

    if latest_stage2 is not None and latest_stage2.status in (
        Stage2Status.COMPLETED.value,
        Stage2Status.COMPLETED_WITH_WARNINGS.value,
    ):
        rename_ops = list(
            db.scalars(
                select(FileRenameOperation)
                .where(FileRenameOperation.stage2_run_id == latest_stage2.id)
                .order_by(FileRenameOperation.original_path.asc())
            ).all()
        )
        extracted_images = list(
            db.scalars(
                select(ExtractedImage)
                .where(ExtractedImage.stage2_run_id == latest_stage2.id)
                .order_by(ExtractedImage.parent_original_path.asc())
            ).all()
        )
        search_jobs = list(
            db.scalars(
                select(ImageSourceSearchJob).where(
                    ImageSourceSearchJob.stage2_run_id == latest_stage2.id
                )
            ).all()
        )
        jobs_by_img_id = {j.extracted_image_id: j for j in search_jobs}
        all_candidates = list(
            db.scalars(
                select(ImageSourceCandidate)
                .where(
                    ImageSourceCandidate.search_job_id.in_([j.id for j in search_jobs])
                )
                .order_by(ImageSourceCandidate.rank.asc())
            ).all()
            if search_jobs
            else []
        )
        cands_by_job_id: dict[str, list[ImageSourceCandidate]] = {}
        for c in all_candidates:
            cands_by_job_id.setdefault(c.search_job_id, []).append(c)

        archive_path = write_stage2_download_archive(
            submission=submission,
            files=files,
            stage2_run=latest_stage2,
            rename_ops=rename_ops,
            extracted_images=extracted_images,
            search_jobs_by_image_id=jobs_by_img_id,
            candidates_by_job_id=cands_by_job_id,
            storage=storage,
        )
        download_filename = (
            f"{submission.competition_id}_{submission.id}_stage2_processed.zip"
        )
        return FileResponse(
            path=str(archive_path),
            media_type="application/zip",
            filename=download_filename,
        )

    archive_path = write_processed_download_archive(
        submission=submission,
        files=files,
        storage=storage,
    )
    download_filename = f"{submission.competition_id}_{submission.id}_stage1_processed.zip"
    return FileResponse(
        path=str(archive_path),
        media_type="application/zip",
        filename=download_filename,
    )
