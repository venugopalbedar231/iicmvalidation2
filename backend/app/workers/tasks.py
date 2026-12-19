"""
Background RQ task definitions for Stage 1, Stage 2, and Stage 5 submission processing.
"""

from datetime import datetime, timezone
import logging

from app.core.config import get_settings
from app.core.storage import get_storage_manager
from app.database.init_db import init_db
from app.database.session import SessionLocal
from app.models.stage2 import Stage2Status
from app.models.stage5 import Stage5RunStatus
from app.models.submission import ProcessingEvent, SubmissionStatus
from app.processing.ai_assessment.orchestrator import Stage5Processor
from app.processing.compliance.evaluator import ComplianceEvaluator
from app.processing.stage1.processor import Stage1Processor
from app.processing.stage2.processor import Stage2Processor
from app.rules.registry import get_rules_registry
from app.workers.local_runner import get_current_local_job_id
from app.workers.queue import enqueue_background_job

logger = logging.getLogger(__name__)


def _resolve_current_job_id() -> str | None:
    local_id = get_current_local_job_id()
    if local_id:
        return local_id
    try:
        from rq import get_current_job

        current_job = get_current_job()
        return str(current_job.id) if current_job else None
    except Exception:
        return None


def worker_heartbeat(source: str = "manual") -> dict[str, str]:
    """Minimal smoke-test task verifying background job execution."""
    return {
        "status": "ok",
        "source": source,
        "processed_at": datetime.now(timezone.utc).isoformat(),
    }


def enqueue_stage2_submission_job(submission_id: str) -> str:
    """Enqueue a Stage 2 processing job and return its job ID."""
    return enqueue_background_job(run_stage2_submission_job, submission_id)


def enqueue_stage5_submission_job(submission_id: str) -> str:
    """Enqueue a Stage 5 multimodal AI-generation assessment job."""
    return enqueue_background_job(run_stage5_submission_job, submission_id)


def enqueue_compliance_evaluation_job(submission_id: str) -> str:
    """Enqueue an Itch 6 rule-based compliance evaluation & reporting job."""
    return enqueue_background_job(run_compliance_evaluation_job, submission_id)


def run_stage1_submission_job(submission_id: str) -> dict[str, str | int | None]:
    """
    RQ worker entrypoint executing Stage 1 ingestion, safe extraction,
    magic-signature inspection, rule evaluation, and automatic conversion.
    Automatically chains Stage 2 on successful Stage 1 completion.
    """
    init_db()
    storage = get_storage_manager()
    storage.ensure_directories()
    settings = get_settings()
    rules_registry = get_rules_registry()

    processor = Stage1Processor(
        storage=storage,
        rules_registry=rules_registry,
        settings=settings,
    )

    logger.info("RQ worker starting Stage 1 job", extra={"submission_id": submission_id})
    db = SessionLocal()
    stage2_job_id: str | None = None
    try:
        submission = processor.process_submission(db, submission_id)
        logger.info(
            "RQ worker completed Stage 1 job",
            extra={
                "submission_id": submission.id,
                "status": submission.status,
                "total_files": submission.total_files,
                "converted_files": submission.converted_files,
                "failed_conversions": submission.failed_conversions,
            },
        )

        # Automatically chain Stage 2 after Stage 1 completes
        if submission.status in (
            SubmissionStatus.COMPLETED.value,
            SubmissionStatus.COMPLETED_WITH_WARNINGS.value,
        ):
            try:
                stage2_job_id = enqueue_stage2_submission_job(submission.id)
                db.add(
                    ProcessingEvent(
                        submission_id=submission.id,
                        stage="stage2",
                        event_type="stage2_job_enqueued",
                        level="info",
                        message=f"Automatically queued Stage 2 RQ job '{stage2_job_id}' after Stage 1 completion.",
                        details_json={"job_id": stage2_job_id},
                    )
                )
                db.commit()
                logger.info(
                    "Chained Stage 2 job after Stage 1 completion",
                    extra={"submission_id": submission.id, "stage2_job_id": stage2_job_id},
                )
            except Exception as exc:
                logger.exception(
                    "Failed to enqueue Stage 2 job after Stage 1 completion",
                    extra={"submission_id": submission.id},
                )
                db.add(
                    ProcessingEvent(
                        submission_id=submission.id,
                        stage="stage2",
                        event_type="stage2_job_enqueue_failed",
                        level="error",
                        message=f"Failed to enqueue Stage 2 job: {exc.__class__.__name__}: {exc}",
                    )
                )
                db.commit()

        return {
            "submission_id": submission.id,
            "status": submission.status,
            "total_files": submission.total_files,
            "converted_files": submission.converted_files,
            "failed_conversions": submission.failed_conversions,
            "stage2_job_id": stage2_job_id,
        }
    finally:
        db.close()


def run_stage2_submission_job(submission_id: str) -> dict[str, str | int]:
    """
    RQ worker entrypoint executing Stage 2 naming convention validation/renaming,
    image extraction & deduplication, reverse-image source discovery, and
    updated manifest packaging.
    """
    init_db()
    storage = get_storage_manager()
    storage.ensure_directories()
    settings = get_settings()

    processor = Stage2Processor(storage=storage, settings=settings)

    logger.info("RQ worker starting Stage 2 job", extra={"submission_id": submission_id})
    db = SessionLocal()
    try:
        rq_job_id = _resolve_current_job_id()

        stage2_run = processor.process_submission(db, submission_id, job_id=rq_job_id)
        logger.info(
            "RQ worker completed Stage 2 job",
            extra={
                "submission_id": submission_id,
                "stage2_run_id": stage2_run.id,
                "status": stage2_run.status,
                "renamed_files": stage2_run.renamed_files,
                "total_images_discovered": stage2_run.total_images_discovered,
            },
        )

        # Automatically chain Stage 5 AI assessment after Stage 2 completes successfully
        stage5_job_id: str | None = None
        if (
            settings.ai_assessment_enabled
            and settings.ai_assessment_auto_chain_after_stage2
            and stage2_run.status
            in (
                Stage2Status.COMPLETED.value,
                Stage2Status.COMPLETED_WITH_WARNINGS.value,
            )
        ):
            try:
                stage5_job_id = enqueue_stage5_submission_job(submission_id)
                db.add(
                    ProcessingEvent(
                        submission_id=submission_id,
                        stage="stage5",
                        event_type="stage5_job_enqueued",
                        level="info",
                        message=(
                            f"Automatically queued Stage 5 AI assessment RQ job '{stage5_job_id}' "
                            "after Stage 2 completion."
                        ),
                        details_json={"job_id": stage5_job_id, "stage2_run_id": stage2_run.id},
                    )
                )
                db.commit()
                logger.info(
                    "Chained Stage 5 job after Stage 2 completion",
                    extra={"submission_id": submission_id, "stage5_job_id": stage5_job_id},
                )
            except Exception as exc:
                logger.exception(
                    "Failed to enqueue Stage 5 job after Stage 2 completion",
                    extra={"submission_id": submission_id},
                )
                db.add(
                    ProcessingEvent(
                        submission_id=submission_id,
                        stage="stage5",
                        event_type="stage5_job_enqueue_failed",
                        level="error",
                        message=f"Failed to enqueue Stage 5 job: {exc.__class__.__name__}: {exc}",
                    )
                )
                db.commit()

        return {
            "submission_id": submission_id,
            "stage2_run_id": stage2_run.id,
            "status": stage2_run.status,
            "renamed_files": stage2_run.renamed_files,
            "total_images_discovered": stage2_run.total_images_discovered,
            "images_with_high_confidence_match": stage2_run.images_with_high_confidence_match,
            "stage5_job_id": stage5_job_id,
        }
    finally:
        db.close()


def run_stage5_submission_job(submission_id: str) -> dict[str, str | int | None]:
    """
    RQ worker entrypoint executing Stage 5 multimodal AI-generation assessment
    using file-specific engines and generating the dedicated Stage 5 report.
    """
    init_db()
    storage = get_storage_manager()
    storage.ensure_directories()
    settings = get_settings()

    processor = Stage5Processor(storage=storage, settings=settings)

    logger.info("RQ worker starting Stage 5 AI assessment job", extra={"submission_id": submission_id})
    db = SessionLocal()
    try:
        rq_job_id = _resolve_current_job_id()

        stage5_run = processor.process_submission(db, submission_id, job_id=rq_job_id)
        logger.info(
            "RQ worker completed Stage 5 AI assessment job",
            extra={
                "submission_id": submission_id,
                "stage5_run_id": stage5_run.id,
                "status": stage5_run.status,
                "assessed_files": stage5_run.assessed_files,
                "red_flag_files": stage5_run.red_flag_files,
            },
        )

        # Automatically chain Itch 6 compliance evaluation after Stage 5 completes
        compliance_job_id: str | None = None
        if (
            settings.compliance_evaluation_enabled
            and settings.compliance_auto_chain_after_stage5
            and stage5_run.status
            in (
                Stage5RunStatus.COMPLETED.value,
                Stage5RunStatus.COMPLETED_WITH_WARNINGS.value,
            )
        ):
            try:
                compliance_job_id = enqueue_compliance_evaluation_job(submission_id)
                db.add(
                    ProcessingEvent(
                        submission_id=submission_id,
                        stage="compliance",
                        event_type="compliance_job_enqueued",
                        level="info",
                        message=(
                            f"Automatically queued Itch 6 compliance evaluation RQ job "
                            f"'{compliance_job_id}' after Stage 5 completion."
                        ),
                        details_json={"job_id": compliance_job_id, "stage5_run_id": stage5_run.id},
                    )
                )
                db.commit()
                logger.info(
                    "Chained Itch 6 compliance evaluation job after Stage 5 completion",
                    extra={"submission_id": submission_id, "compliance_job_id": compliance_job_id},
                )
            except Exception as exc:
                logger.exception(
                    "Failed to enqueue Itch 6 compliance evaluation job after Stage 5 completion",
                    extra={"submission_id": submission_id},
                )
                db.add(
                    ProcessingEvent(
                        submission_id=submission_id,
                        stage="compliance",
                        event_type="compliance_job_enqueue_failed",
                        level="error",
                        message=f"Failed to enqueue compliance evaluation job: {exc.__class__.__name__}: {exc}",
                    )
                )
                db.commit()

        return {
            "submission_id": submission_id,
            "stage5_run_id": stage5_run.id,
            "status": stage5_run.status,
            "total_files": stage5_run.total_files,
            "assessed_files": stage5_run.assessed_files,
            "insufficient_evidence_files": stage5_run.insufficient_evidence_files,
            "not_assessable_files": stage5_run.not_assessable_files,
            "failed_files": stage5_run.failed_files,
            "red_flag_files": stage5_run.red_flag_files,
            "compliance_job_id": compliance_job_id,
        }
    finally:
        db.close()


def run_compliance_evaluation_job(submission_id: str) -> dict[str, str | int | None]:
    """
    RQ worker entrypoint executing Itch 6 rule-based compliance evaluation
    and generating the final PDF & JSON submission compliance reports.
    """
    init_db()
    storage = get_storage_manager()
    storage.ensure_directories()
    settings = get_settings()
    rules_registry = get_rules_registry()

    evaluator = ComplianceEvaluator(
        storage=storage,
        rules_registry=rules_registry,
        settings=settings,
    )

    logger.info(
        "RQ worker starting Itch 6 compliance evaluation job",
        extra={"submission_id": submission_id},
    )
    db = SessionLocal()
    try:
        rq_job_id = _resolve_current_job_id()

        run = evaluator.evaluate_submission(db, submission_id, job_id=rq_job_id)
        logger.info(
            "RQ worker completed Itch 6 compliance evaluation job",
            extra={
                "submission_id": submission_id,
                "compliance_run_id": run.id,
                "evaluation_status": run.evaluation_status,
                "overall_status": run.overall_status,
                "confirmed_violations": run.confirmed_violations,
                "potential_violations": run.potential_violations,
                "manual_review_findings": run.manual_review_findings,
            },
        )
        return {
            "submission_id": submission_id,
            "compliance_run_id": run.id,
            "evaluation_status": run.evaluation_status,
            "overall_status": run.overall_status,
            "total_applicable_rules": run.total_applicable_rules,
            "compliant_rules": run.compliant_rules,
            "confirmed_violations": run.confirmed_violations,
            "potential_violations": run.potential_violations,
            "manual_review_findings": run.manual_review_findings,
            "not_verifiable_rules": run.not_verifiable_rules,
        }
    finally:
        db.close()
