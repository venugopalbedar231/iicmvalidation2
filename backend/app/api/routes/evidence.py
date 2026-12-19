import logging
import shutil
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.binaries import resolve_ffprobe_binary
from app.core.config import get_settings
from app.core.exceptions import (
    EvidenceIntegrityError,
    EvidenceNotFoundError,
    EvidenceValidationError,
    SubmissionFileNotFoundError,
    SubmissionNotFoundError,
)
from app.core.storage import StorageArea, StorageManager, get_storage_manager
from app.database.session import get_db
from app.models.evidence import (
    EvidenceAuditLog,
    EvidenceCategory,
    EvidenceVerificationStatus,
    OrganizerAssetFile,
    OrganizerEvidence,
    OrganizerTimestampRecord,
    TimestampMatchStatus,
)
from app.models.submission import Submission, SubmissionFile
from app.processing.evidence.assets import (
    BaseAnimationComparisonItem,
    StockPackMatchSummary,
    build_base_animation_comparisons,
    match_submission_against_stock_packs,
)
from app.processing.evidence.service import (
    COMPETITION_EVIDENCE_REQUIREMENTS,
    add_evidence_note,
    associate_evidence,
    get_submission_organizer_evidence_bundle,
    import_timestamp_evidence,
    resolve_evidence_download_path,
    update_evidence_verification,
    upload_organizer_evidence,
)
from app.schemas.evidence import (
    BaseAnimationComparisonSchema,
    BaseAnimationsListResponse,
    EvidenceAssociateRequest,
    EvidenceAuditHistoryResponse,
    EvidenceAuditLogSchema,
    EvidenceHealthResponse,
    EvidenceNoteRequest,
    EvidenceRequirementStatusSchema,
    EvidenceStatusCountsSchema,
    EvidenceUploadResponse,
    EvidenceVerifyRequest,
    OrganizerAssetFileSchema,
    OrganizerAssetInventoryResponse,
    OrganizerEvidenceDetailResponse,
    OrganizerEvidenceListResponse,
    OrganizerEvidenceSummarySchema,
    OrganizerTimestampRecordSchema,
    StockMatchRecordSchema,
    StockPackMatchSummarySchema,
    SubmissionEvidenceOverviewResponse,
    TimestampImportResponse,
    UnmatchedEvidenceQueueResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/evidence", tags=["Itch 7 Organizer Evidence"])


def _api_prefix() -> str:
    return get_settings().api_v1_prefix


def _to_audit_schema(row: EvidenceAuditLog) -> EvidenceAuditLogSchema:
    return EvidenceAuditLogSchema(
        id=row.id,
        evidence_id=row.evidence_id,
        submission_id=row.submission_id,
        action=row.action,
        previous_status=row.previous_status,
        new_status=row.new_status,
        note=row.note,
        details=row.details_json or {},
        created_at=row.created_at,
    )


def _to_ts_schema(row: OrganizerTimestampRecord) -> OrganizerTimestampRecordSchema:
    return OrganizerTimestampRecordSchema(
        id=row.id,
        evidence_id=row.evidence_id,
        record_type=row.record_type,
        competition_id=row.competition_id,
        submission_id=row.submission_id,
        matched_file_id=row.matched_file_id,
        participant_id=row.participant_id,
        screenshot_identifier=row.screenshot_identifier,
        official_timestamp=row.official_timestamp,
        official_timestamp_raw=row.official_timestamp_raw,
        original_timezone=row.original_timezone,
        source_platform=row.source_platform,
        source_filename=row.source_filename,
        row_number=row.row_number,
        imported_at=row.imported_at,
        organizer_notes=row.organizer_notes,
        match_status=row.match_status,
        match_confidence=row.match_confidence,
        verification_status=row.verification_status,
        metadata=row.metadata_json or {},
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_asset_schema(row: OrganizerAssetFile) -> OrganizerAssetFileSchema:
    return OrganizerAssetFileSchema(
        id=row.id,
        evidence_id=row.evidence_id,
        competition_id=row.competition_id,
        relative_path=row.relative_path,
        filename=row.filename,
        sha256=row.sha256,
        perceptual_hash=row.perceptual_hash,
        mime_type=row.mime_type,
        detected_format=row.detected_format,
        size_bytes=row.size_bytes,
        width=row.width,
        height=row.height,
        download_url=f"{_api_prefix()}/evidence/{row.evidence_id}/assets/{row.id}/download",
        metadata=row.metadata_json or {},
        created_at=row.created_at,
    )


def _to_evidence_schema(
    ev: OrganizerEvidence,
    *,
    ts_count: int = 0,
    asset_count: int = 0,
    audit_count: int = 0,
) -> OrganizerEvidenceSummarySchema:
    return OrganizerEvidenceSummarySchema(
        id=ev.id,
        evidence_category=ev.evidence_category,
        competition_id=ev.competition_id,
        event_name=ev.event_name,
        submission_id=ev.submission_id,
        participant_id=ev.participant_id,
        original_filename=ev.original_filename,
        sha256=ev.sha256,
        size_bytes=ev.size_bytes,
        mime_type=ev.mime_type,
        detected_format=ev.detected_format,
        source_type=ev.source_type,
        source_platform=ev.source_platform,
        source_timestamp=ev.source_timestamp,
        source_timestamp_raw=ev.source_timestamp_raw,
        source_timezone=ev.source_timezone,
        imported_at=ev.imported_at,
        verification_status=ev.verification_status,
        is_duplicate=ev.is_duplicate,
        duplicate_of_evidence_id=ev.duplicate_of_evidence_id,
        evaluator_notes=ev.evaluator_notes,
        metadata=ev.metadata_json or {},
        download_url=f"{_api_prefix()}/evidence/{ev.id}/download",
        timestamp_records_count=ts_count,
        asset_files_count=asset_count,
        audit_log_count=audit_count,
        created_at=ev.created_at,
        updated_at=ev.updated_at,
    )


def _to_stock_summary_schema(summary: StockPackMatchSummary) -> StockPackMatchSummarySchema:
    return StockPackMatchSummarySchema(
        packs_available=summary.packs_available,
        verified_packs_available=summary.verified_packs_available,
        total_catalogued_assets=summary.total_catalogued_assets,
        distinct_exact_sha256_count=len(summary.distinct_exact_asset_ids),
        distinct_verified_exact_sha256_count=len(summary.distinct_verified_exact_asset_ids),
        distinct_visual_similarity_count=len(summary.distinct_visual_candidate_asset_ids),
        exact_sha256_matches=[
            StockMatchRecordSchema(**m.__dict__) for m in summary.exact_sha256_matches
        ],
        visual_similarity_matches=[
            StockMatchRecordSchema(**m.__dict__) for m in summary.visual_similarity_matches
        ],
    )


def _to_base_comp_schema(
    item: BaseAnimationComparisonItem,
    submission_id: str | None = None,
) -> BaseAnimationComparisonSchema:
    sub_url = (
        f"{_api_prefix()}/evidence/submissions/{submission_id}/files/{item.submitted_video_file_id}/download"
        if (submission_id and item.submitted_video_file_id)
        else None
    )
    return BaseAnimationComparisonSchema(
        evidence_id=item.evidence_id,
        filename=item.filename,
        sha256=item.sha256,
        verification_status=item.verification_status,
        event_name=item.event_name,
        evaluator_notes=item.evaluator_notes,
        base_download_url=f"{_api_prefix()}/evidence/{item.evidence_id}/download",
        base_video_metadata=item.base_video_metadata,
        submitted_video_file_id=item.submitted_video_file_id,
        submitted_video_filename=item.submitted_video_filename,
        submitted_video_sha256=item.submitted_video_sha256,
        submitted_video_download_url=sub_url,
        submitted_video_metadata=item.submitted_video_metadata,
        factual_comparison=item.factual_comparison,
        limitations_notice=item.limitations_notice,
    )


def _batch_counts(
    db: Session, evidence_ids: list[str]
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    ts_counts: dict[str, int] = {}
    asset_counts: dict[str, int] = {}
    audit_counts: dict[str, int] = {}
    if not evidence_ids:
        return ts_counts, asset_counts, audit_counts

    for eid, cnt in db.execute(
        select(OrganizerTimestampRecord.evidence_id, func.count(OrganizerTimestampRecord.id))
        .where(OrganizerTimestampRecord.evidence_id.in_(evidence_ids))
        .group_by(OrganizerTimestampRecord.evidence_id)
    ).all():
        ts_counts[str(eid)] = int(cnt)

    for eid, cnt in db.execute(
        select(OrganizerAssetFile.evidence_id, func.count(OrganizerAssetFile.id))
        .where(OrganizerAssetFile.evidence_id.in_(evidence_ids))
        .group_by(OrganizerAssetFile.evidence_id)
    ).all():
        asset_counts[str(eid)] = int(cnt)

    for eid, cnt in db.execute(
        select(EvidenceAuditLog.evidence_id, func.count(EvidenceAuditLog.id))
        .where(EvidenceAuditLog.evidence_id.in_(evidence_ids))
        .group_by(EvidenceAuditLog.evidence_id)
    ).all():
        audit_counts[str(eid)] = int(cnt)

    return ts_counts, asset_counts, audit_counts


def _parse_category(raw: str) -> EvidenceCategory:
    try:
        return EvidenceCategory(raw.strip())
    except ValueError as exc:
        raise EvidenceValidationError(
            f"Unsupported evidence category '{raw}'. Valid categories: "
            f"{', '.join(c.value for c in EvidenceCategory)}.",
            error_code="invalid_evidence_category",
        ) from exc


@router.get(
    "/health",
    response_model=EvidenceHealthResponse,
    summary="Check Itch 7 organizer evidence subsystem health",
)
def get_evidence_health(
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
) -> EvidenceHealthResponse:
    storage.ensure_directories()
    ev_dir = storage.area_path(StorageArea.EVIDENCE)
    try:
        import openpyxl  # noqa: F401

        xlsx_ok = True
    except Exception:
        xlsx_ok = False

    ffprobe_ok = resolve_ffprobe_binary() is not None
    total = db.scalar(select(func.count(OrganizerEvidence.id))) or 0
    unmatched_ev = (
        db.scalar(
            select(func.count(OrganizerEvidence.id)).where(
                OrganizerEvidence.verification_status == EvidenceVerificationStatus.UNMATCHED.value
            )
        )
        or 0
    )
    unmatched_ts = (
        db.scalar(
            select(func.count(OrganizerTimestampRecord.id)).where(
                OrganizerTimestampRecord.match_status != TimestampMatchStatus.MATCHED.value
            )
        )
        or 0
    )
    ready = ev_dir.is_dir()
    return EvidenceHealthResponse(
        status="healthy" if ready else "degraded",
        storage_evidence_area_ready=ready,
        xlsx_import_supported=xlsx_ok,
        ffprobe_available=ffprobe_ok,
        total_evidence_records=int(total),
        unmatched_records=int(unmatched_ev) + int(unmatched_ts),
        supported_categories=[c.value for c in EvidenceCategory],
    )


@router.post(
    "/upload",
    response_model=EvidenceUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload an immutable organizer evidence file (alpha-map proof, stock pack, base animation, manual evidence)",
)
async def upload_evidence_endpoint(
    file: UploadFile = File(...),
    evidence_category: str = Form(...),
    competition_id: str = Form(...),
    submission_id: str | None = Form(default=None),
    participant_id: str | None = Form(default=None),
    event_name: str | None = Form(default=None),
    source_type: str = Form(default="manual_upload"),
    source_platform: str | None = Form(default=None),
    source_timestamp: str | None = Form(default=None),
    source_timezone: str | None = Form(default=None),
    evaluator_notes: str = Form(default=""),
    target_rule_ids: str = Form(default=""),
    expected_sha256: str | None = Form(default=None),
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
) -> EvidenceUploadResponse:
    category = _parse_category(evidence_category)
    raw_bytes = await file.read()
    parsed_rule_ids = [r.strip() for r in target_rule_ids.split(",") if r.strip()]

    ev = upload_organizer_evidence(
        db,
        storage=storage,
        filename=file.filename or "",
        data=raw_bytes,
        category=category,
        competition_id=competition_id.strip(),
        submission_id=submission_id.strip() if submission_id and submission_id.strip() else None,
        participant_id=participant_id,
        event_name=event_name,
        source_type=source_type,
        source_platform=source_platform,
        source_timestamp_raw=source_timestamp,
        source_timezone=source_timezone,
        evaluator_notes=evaluator_notes,
        target_rule_ids=parsed_rule_ids,
        expected_sha256=expected_sha256,
    )
    ts_c, asset_c, audit_c = _batch_counts(db, [ev.id])
    return EvidenceUploadResponse(
        evidence=_to_evidence_schema(
            ev,
            ts_count=ts_c.get(ev.id, 0),
            asset_count=asset_c.get(ev.id, 0),
            audit_count=audit_c.get(ev.id, 0),
        ),
        message=(
            f"Uploaded immutable organizer evidence '{ev.original_filename}' "
            f"(status='{ev.verification_status}'; explicit evaluator verification required)."
        ),
    )


@router.post(
    "/imports/timestamps",
    response_model=TimestampImportResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Import official screenshot or competition portal submission timestamps from CSV or XLSX",
)
async def import_timestamps_endpoint(
    file: UploadFile = File(...),
    evidence_category: str = Form(...),
    competition_id: str = Form(...),
    submission_id: str | None = Form(default=None),
    event_name: str | None = Form(default=None),
    source_platform: str | None = Form(default=None),
    evaluator_notes: str = Form(default=""),
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
) -> TimestampImportResponse:
    category = _parse_category(evidence_category)
    raw_bytes = await file.read()

    ev, rows, summary = import_timestamp_evidence(
        db,
        storage=storage,
        filename=file.filename or "",
        data=raw_bytes,
        category=category,
        competition_id=competition_id.strip(),
        submission_id=submission_id.strip() if submission_id and submission_id.strip() else None,
        event_name=event_name,
        source_platform=source_platform,
        evaluator_notes=evaluator_notes,
    )
    _, _, audit_c = _batch_counts(db, [ev.id])
    return TimestampImportResponse(
        evidence=_to_evidence_schema(
            ev,
            ts_count=len(rows),
            asset_count=0,
            audit_count=audit_c.get(ev.id, 0),
        ),
        summary=summary,
        records=[_to_ts_schema(r) for r in rows],
        message=(
            f"Imported {summary['total_rows']} timestamp record(s) from '{ev.original_filename}' "
            f"({summary['matched_rows']} matched, {summary['unmatched_rows']} unmatched, "
            f"{summary['ambiguous_rows']} ambiguous). Records await evaluator verification."
        ),
    )


@router.get(
    "",
    response_model=OrganizerEvidenceListResponse,
    summary="List and filter organizer evidence inventory",
)
def list_evidence_endpoint(
    category: str | None = Query(default=None),
    competition_id: str | None = Query(default=None),
    submission_id: str | None = Query(default=None),
    participant_id: str | None = Query(default=None),
    verification_status: str | None = Query(default=None),
    unmatched_only: bool = Query(default=False),
    search: str | None = Query(default=None, max_length=120),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> OrganizerEvidenceListResponse:
    stmt = select(OrganizerEvidence)
    if category:
        stmt = stmt.where(OrganizerEvidence.evidence_category == category)
    if competition_id:
        stmt = stmt.where(OrganizerEvidence.competition_id == competition_id)
    if submission_id:
        stmt = stmt.where(OrganizerEvidence.submission_id == submission_id)
    if participant_id:
        stmt = stmt.where(OrganizerEvidence.participant_id.ilike(f"%{participant_id.strip()}%"))
    if verification_status:
        stmt = stmt.where(OrganizerEvidence.verification_status == verification_status)
    if unmatched_only:
        stmt = stmt.where(
            OrganizerEvidence.verification_status.in_(
                [
                    EvidenceVerificationStatus.UNMATCHED.value,
                    EvidenceVerificationStatus.REQUIRES_REVIEW.value,
                ]
            )
        )
    if search and search.strip():
        pat = f"%{search.strip()}%"
        stmt = stmt.where(
            or_(
                OrganizerEvidence.id.ilike(pat),
                OrganizerEvidence.original_filename.ilike(pat),
                OrganizerEvidence.participant_id.ilike(pat),
                OrganizerEvidence.source_platform.ilike(pat),
                OrganizerEvidence.evaluator_notes.ilike(pat),
                OrganizerEvidence.sha256.ilike(pat),
            )
        )

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = list(
        db.scalars(
            stmt.order_by(OrganizerEvidence.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )

    # Status breakdown across current competition filter
    count_stmt = select(
        OrganizerEvidence.verification_status, func.count(OrganizerEvidence.id)
    )
    if competition_id:
        count_stmt = count_stmt.where(OrganizerEvidence.competition_id == competition_id)
    status_map: dict[str, int] = {}
    for st_val, cnt in db.execute(
        count_stmt.group_by(OrganizerEvidence.verification_status)
    ).all():
        status_map[str(st_val)] = int(cnt)

    counts = EvidenceStatusCountsSchema(
        total=sum(status_map.values()),
        pending=status_map.get(EvidenceVerificationStatus.PENDING.value, 0),
        matched=status_map.get(EvidenceVerificationStatus.MATCHED.value, 0),
        unmatched=status_map.get(EvidenceVerificationStatus.UNMATCHED.value, 0),
        verified=status_map.get(EvidenceVerificationStatus.VERIFIED.value, 0),
        rejected=status_map.get(EvidenceVerificationStatus.REJECTED.value, 0),
        requires_review=status_map.get(EvidenceVerificationStatus.REQUIRES_REVIEW.value, 0),
    )

    eids = [r.id for r in rows]
    ts_c, asset_c, audit_c = _batch_counts(db, eids)
    return OrganizerEvidenceListResponse(
        total=int(total),
        page=page,
        page_size=page_size,
        counts=counts,
        items=[
            _to_evidence_schema(
                r,
                ts_count=ts_c.get(r.id, 0),
                asset_count=asset_c.get(r.id, 0),
                audit_count=audit_c.get(r.id, 0),
            )
            for r in rows
        ],
    )


@router.get(
    "/unmatched",
    response_model=UnmatchedEvidenceQueueResponse,
    summary="Retrieve unmatched organizer evidence and timestamp records awaiting manual reconciliation",
)
def get_unmatched_evidence_queue(
    competition_id: str | None = Query(default=None),
    category: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> UnmatchedEvidenceQueueResponse:
    ev_stmt = select(OrganizerEvidence).where(
        OrganizerEvidence.verification_status.in_(
            [
                EvidenceVerificationStatus.UNMATCHED.value,
                EvidenceVerificationStatus.REQUIRES_REVIEW.value,
            ]
        )
    )
    ts_stmt = select(OrganizerTimestampRecord).where(
        OrganizerTimestampRecord.match_status != TimestampMatchStatus.MATCHED.value
    )
    if competition_id:
        ev_stmt = ev_stmt.where(OrganizerEvidence.competition_id == competition_id)
        ts_stmt = ts_stmt.where(OrganizerTimestampRecord.competition_id == competition_id)
    if category:
        ev_stmt = ev_stmt.where(OrganizerEvidence.evidence_category == category)
        if category == EvidenceCategory.SCREENSHOT_TIMESTAMPS.value:
            ts_stmt = ts_stmt.where(OrganizerTimestampRecord.record_type == "screenshot_timestamp")
        elif category == EvidenceCategory.PORTAL_SUBMISSION_TIMESTAMPS.value:
            ts_stmt = ts_stmt.where(
                OrganizerTimestampRecord.record_type == "portal_submission_timestamp"
            )

    ev_rows = list(db.scalars(ev_stmt.order_by(OrganizerEvidence.created_at.desc())).all())
    ts_rows = list(
        db.scalars(
            ts_stmt.order_by(OrganizerTimestampRecord.created_at.desc())
        ).all()
    )
    eids = [r.id for r in ev_rows]
    ts_c, asset_c, audit_c = _batch_counts(db, eids)
    return UnmatchedEvidenceQueueResponse(
        competition_id=competition_id,
        unmatched_evidence_total=len(ev_rows),
        unmatched_timestamp_records_total=len(ts_rows),
        unmatched_evidence=[
            _to_evidence_schema(
                r,
                ts_count=ts_c.get(r.id, 0),
                asset_count=asset_c.get(r.id, 0),
                audit_count=audit_c.get(r.id, 0),
            )
            for r in ev_rows
        ],
        unmatched_timestamp_records=[_to_ts_schema(r) for r in ts_rows],
    )


@router.get(
    "/assets",
    response_model=OrganizerAssetInventoryResponse,
    summary="Retrieve organizer official stock pack & reference asset inventory (with optional submission match report)",
)
def get_organizer_assets_endpoint(
    competition_id: str | None = Query(default=None),
    submission_id: str | None = Query(default=None),
    evidence_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> OrganizerAssetInventoryResponse:
    effective_comp_id = competition_id
    if submission_id:
        sub = db.get(Submission, submission_id)
        if sub is None:
            raise SubmissionNotFoundError(submission_id)
        effective_comp_id = sub.competition_id

    pack_stmt = select(OrganizerEvidence).where(
        OrganizerEvidence.evidence_category == EvidenceCategory.OFFICIAL_STOCK_PACK.value
    )
    if effective_comp_id:
        pack_stmt = pack_stmt.where(OrganizerEvidence.competition_id == effective_comp_id)
    if evidence_id:
        pack_stmt = pack_stmt.where(OrganizerEvidence.id == evidence_id)

    packs = list(db.scalars(pack_stmt.order_by(OrganizerEvidence.created_at.desc())).all())
    pack_ids = [p.id for p in packs]
    assets: list[OrganizerAssetFile] = []
    if pack_ids:
        assets = list(
            db.scalars(
                select(OrganizerAssetFile)
                .where(OrganizerAssetFile.evidence_id.in_(pack_ids))
                .order_by(OrganizerAssetFile.relative_path.asc())
            ).all()
        )

    sub_matches: StockPackMatchSummarySchema | None = None
    if submission_id and effective_comp_id:
        summary = match_submission_against_stock_packs(
            db, submission_id=submission_id, competition_id=effective_comp_id
        )
        sub_matches = _to_stock_summary_schema(summary)

    ts_c, asset_c, audit_c = _batch_counts(db, pack_ids)
    return OrganizerAssetInventoryResponse(
        competition_id=effective_comp_id,
        submission_id=submission_id,
        total_packs=len(packs),
        total_assets=len(assets),
        packs=[
            _to_evidence_schema(
                p,
                ts_count=ts_c.get(p.id, 0),
                asset_count=asset_c.get(p.id, 0),
                audit_count=audit_c.get(p.id, 0),
            )
            for p in packs
        ],
        assets=[_to_asset_schema(a) for a in assets],
        submission_matches=sub_matches,
    )


@router.get(
    "/base-animations",
    response_model=BaseAnimationsListResponse,
    summary="Retrieve official base animations and optional side-by-side comparison workspace data",
)
def get_base_animations_endpoint(
    competition_id: str | None = Query(default="3d_animation_competition"),
    submission_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
) -> BaseAnimationsListResponse:
    effective_comp_id = competition_id or "3d_animation_competition"
    if submission_id:
        sub = db.get(Submission, submission_id)
        if sub is None:
            raise SubmissionNotFoundError(submission_id)
        effective_comp_id = sub.competition_id

    items = build_base_animation_comparisons(
        db,
        competition_id=effective_comp_id,
        submission_id=submission_id,
        storage=storage,
    )
    return BaseAnimationsListResponse(
        competition_id=effective_comp_id,
        submission_id=submission_id,
        total=len(items),
        items=[_to_base_comp_schema(i, submission_id=submission_id) for i in items],
    )


@router.get(
    "/submissions/{submission_id}/overview",
    response_model=SubmissionEvidenceOverviewResponse,
    summary="Retrieve complete submission-scoped organizer evidence overview, missing items, and rule dependencies",
)
def get_submission_evidence_overview(
    submission_id: str,
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
) -> SubmissionEvidenceOverviewResponse:
    sub = db.get(Submission, submission_id)
    if sub is None:
        raise SubmissionNotFoundError(submission_id)

    bundle = get_submission_organizer_evidence_bundle(db, submission=sub, storage=storage)
    ev_items: list[OrganizerEvidence] = bundle["evidence_items"]
    eids = [e.id for e in ev_items]
    ts_c, asset_c, audit_c = _batch_counts(db, eids)

    return SubmissionEvidenceOverviewResponse(
        submission_id=sub.id,
        competition_id=sub.competition_id,
        competition_name=sub.competition_name,
        validator_uploaded_at=sub.uploaded_at,
        evidence_items=[
            _to_evidence_schema(
                e,
                ts_count=ts_c.get(e.id, 0),
                asset_count=asset_c.get(e.id, 0),
                audit_count=audit_c.get(e.id, 0),
            )
            for e in ev_items
        ],
        timestamp_records=[_to_ts_schema(r) for r in bundle["timestamp_records"]],
        requirements=[
            EvidenceRequirementStatusSchema(**req) for req in bundle["requirements_status"]
        ],
        missing_categories=bundle["missing_categories"],
        unmatched_competition_evidence_count=bundle["unmatched_competition_evidence_count"],
        unmatched_competition_timestamp_records_count=bundle[
            "unmatched_competition_timestamp_records_count"
        ],
        stock_pack_matches=_to_stock_summary_schema(bundle["stock_pack_matches"]),
        base_animation_comparisons=[
            _to_base_comp_schema(c, submission_id=sub.id)
            for c in bundle["base_animation_comparisons"]
        ],
    )


@router.get(
    "/submissions/{submission_id}/files/{file_id}/download",
    summary="Safely stream a submitted file (e.g. MP4) for side-by-side comparison with organizer reference assets",
)
def download_submission_file_for_comparison(
    submission_id: str,
    file_id: str,
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
):
    sub = db.get(Submission, submission_id)
    if sub is None:
        raise SubmissionNotFoundError(submission_id)
    sf = db.get(SubmissionFile, file_id)
    if sf is None or sf.submission_id != sub.id:
        raise SubmissionFileNotFoundError(submission_id, file_id)

    for base_dir, rel_path in (
        (storage.submission_stage1_dir(sub.id), sf.processed_path),
        (storage.submission_original_dir(sub.id), sf.original_path),
    ):
        if not rel_path:
            continue
        candidate = storage.safe_resolve_under(base_dir, rel_path)
        if candidate.is_file():
            return FileResponse(
                path=str(candidate),
                media_type=sf.mime_type or "application/octet-stream",
                filename=sf.processed_filename or sf.original_filename,
            )

    raise SubmissionFileNotFoundError(submission_id, file_id)


@router.get(
    "/{evidence_id}",
    response_model=OrganizerEvidenceDetailResponse,
    summary="Retrieve full organizer evidence detail, SHA-256 integrity status, records, assets, and audit history",
)
def get_evidence_detail_endpoint(
    evidence_id: str,
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
) -> OrganizerEvidenceDetailResponse:
    ev = db.get(OrganizerEvidence, evidence_id)
    if ev is None:
        raise EvidenceNotFoundError(evidence_id)

    integrity_ok = True
    try:
        resolve_evidence_download_path(storage=storage, evidence=ev, verify_integrity=True)
    except EvidenceIntegrityError:
        integrity_ok = False
    except Exception:
        integrity_ok = False

    ts_rows = list(
        db.scalars(
            select(OrganizerTimestampRecord)
            .where(OrganizerTimestampRecord.evidence_id == ev.id)
            .order_by(OrganizerTimestampRecord.row_number.asc(), OrganizerTimestampRecord.created_at.asc())
        ).all()
    )
    asset_rows = list(
        db.scalars(
            select(OrganizerAssetFile)
            .where(OrganizerAssetFile.evidence_id == ev.id)
            .order_by(OrganizerAssetFile.relative_path.asc())
        ).all()
    )
    audit_rows = list(
        db.scalars(
            select(EvidenceAuditLog)
            .where(EvidenceAuditLog.evidence_id == ev.id)
            .order_by(EvidenceAuditLog.created_at.desc())
        ).all()
    )

    dependent_rules: list[str] = []
    for req in COMPETITION_EVIDENCE_REQUIREMENTS.get(ev.competition_id, []):
        if req["category"] == ev.evidence_category:
            dependent_rules.extend(req["dependent_rule_ids"])
    meta_rules = (ev.metadata_json or {}).get("target_rule_ids") or []
    dependent_rules = sorted(set(dependent_rules + list(meta_rules)))

    return OrganizerEvidenceDetailResponse(
        evidence=_to_evidence_schema(
            ev,
            ts_count=len(ts_rows),
            asset_count=len(asset_rows),
            audit_count=len(audit_rows),
        ),
        integrity_verified=integrity_ok,
        timestamp_records=[_to_ts_schema(r) for r in ts_rows],
        asset_files=[_to_asset_schema(a) for a in asset_rows],
        audit_logs=[_to_audit_schema(a) for a in audit_rows],
        dependent_rule_ids=dependent_rules,
    )


@router.get(
    "/{evidence_id}/download",
    summary="Download the original immutable organizer evidence file after SHA-256 verification",
)
def download_evidence_endpoint(
    evidence_id: str,
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
):
    ev = db.get(OrganizerEvidence, evidence_id)
    if ev is None:
        raise EvidenceNotFoundError(evidence_id)

    disk_path = resolve_evidence_download_path(storage=storage, evidence=ev, verify_integrity=True)
    return FileResponse(
        path=str(disk_path),
        media_type=ev.mime_type or "application/octet-stream",
        filename=ev.original_filename,
    )


@router.get(
    "/{evidence_id}/assets/{asset_id}/download",
    summary="Download or preview an individual catalogued asset from an official stock pack",
)
def download_organizer_asset_endpoint(
    evidence_id: str,
    asset_id: str,
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
):
    asset = db.get(OrganizerAssetFile, asset_id)
    if asset is None or asset.evidence_id != evidence_id:
        raise EvidenceNotFoundError(f"{evidence_id}/{asset_id}")

    disk_path = storage.safe_resolve_under(storage.root, asset.storage_path)
    if not disk_path.is_file():
        raise EvidenceNotFoundError(f"{evidence_id}/{asset_id}")
    return FileResponse(
        path=str(disk_path),
        media_type=asset.mime_type or "application/octet-stream",
        filename=asset.filename,
    )


@router.post(
    "/{evidence_id}/associate",
    response_model=OrganizerEvidenceDetailResponse,
    summary="Associate organizer evidence or an unmatched timestamp row with a submission/participant",
)
def associate_evidence_endpoint(
    evidence_id: str,
    payload: EvidenceAssociateRequest,
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
) -> OrganizerEvidenceDetailResponse:
    associate_evidence(
        db,
        evidence_id=evidence_id,
        submission_id=payload.submission_id,
        participant_id=payload.participant_id,
        timestamp_record_id=payload.timestamp_record_id,
        matched_file_id=payload.matched_file_id,
        note=payload.note,
    )
    return get_evidence_detail_endpoint(evidence_id=evidence_id, db=db, storage=storage)


@router.post(
    "/{evidence_id}/verify",
    response_model=OrganizerEvidenceDetailResponse,
    summary="Explicitly verify, reject, or flag organizer evidence for review (append-only audit)",
)
def verify_evidence_endpoint(
    evidence_id: str,
    payload: EvidenceVerifyRequest,
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
) -> OrganizerEvidenceDetailResponse:
    update_evidence_verification(
        db,
        storage=storage,
        evidence_id=evidence_id,
        new_status=payload.verification_status,
        evaluator_notes=payload.evaluator_notes,
        timestamp_record_ids=payload.timestamp_record_ids or None,
    )
    return get_evidence_detail_endpoint(evidence_id=evidence_id, db=db, storage=storage)


@router.post(
    "/{evidence_id}/notes",
    response_model=OrganizerEvidenceDetailResponse,
    summary="Append evaluator notes to an organizer evidence record",
)
def add_evidence_note_endpoint(
    evidence_id: str,
    payload: EvidenceNoteRequest,
    db: Session = Depends(get_db),
    storage: StorageManager = Depends(get_storage_manager),
) -> OrganizerEvidenceDetailResponse:
    add_evidence_note(db, evidence_id=evidence_id, note=payload.note)
    return get_evidence_detail_endpoint(evidence_id=evidence_id, db=db, storage=storage)


@router.get(
    "/{evidence_id}/audit",
    response_model=EvidenceAuditHistoryResponse,
    summary="Retrieve append-only audit log history for an organizer evidence record",
)
def get_evidence_audit_history_endpoint(
    evidence_id: str,
    db: Session = Depends(get_db),
) -> EvidenceAuditHistoryResponse:
    ev = db.get(OrganizerEvidence, evidence_id)
    if ev is None:
        raise EvidenceNotFoundError(evidence_id)

    rows = list(
        db.scalars(
            select(EvidenceAuditLog)
            .where(EvidenceAuditLog.evidence_id == ev.id)
            .order_by(EvidenceAuditLog.created_at.desc())
        ).all()
    )
    return EvidenceAuditHistoryResponse(
        evidence_id=ev.id,
        total=len(rows),
        items=[_to_audit_schema(r) for r in rows],
    )
