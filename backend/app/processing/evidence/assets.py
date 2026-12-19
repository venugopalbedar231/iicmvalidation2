from dataclasses import dataclass, field
import io
import json
from pathlib import Path, PurePosixPath
import subprocess
from typing import Any
import zipfile

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.binaries import resolve_ffprobe_binary
from app.core.config import Settings, get_settings
from app.core.storage import StorageManager
from app.models.evidence import (
    EvidenceCategory,
    EvidenceVerificationStatus,
    OrganizerAssetFile,
    OrganizerEvidence,
)
from app.models.stage2 import ExtractedImage, Stage2Run
from app.models.submission import SubmissionFile
from app.processing.evidence.security import compute_sha256_bytes, detect_magic_format
from app.processing.image_extraction.hashing import (
    decode_and_fingerprint_image,
    hamming_distance,
)

_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".tif", ".gif"})


@dataclass
class ExtractedAssetDraft:
    relative_path: str
    filename: str
    storage_path: str
    sha256: str
    perceptual_hash: str | None
    mime_type: str
    detected_format: str
    size_bytes: int
    width: int | None = None
    height: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class StockMatchRecord:
    match_type: str  # "exact_sha256" | "visual_similarity_dhash"
    organizer_evidence_id: str
    organizer_evidence_filename: str
    organizer_verification_status: str
    asset_file_id: str
    asset_filename: str
    asset_relative_path: str
    asset_sha256: str
    submission_file_id: str | None
    submission_filename: str | None
    extracted_image_id: str | None
    matched_sha256: str | None
    hamming_distance: int | None
    provenance_note: str


@dataclass
class StockPackMatchSummary:
    packs_available: int
    verified_packs_available: int
    total_catalogued_assets: int
    exact_sha256_matches: list[StockMatchRecord] = field(default_factory=list)
    visual_similarity_matches: list[StockMatchRecord] = field(default_factory=list)
    distinct_exact_asset_ids: list[str] = field(default_factory=list)
    distinct_verified_exact_asset_ids: list[str] = field(default_factory=list)
    distinct_visual_candidate_asset_ids: list[str] = field(default_factory=list)
    pack_evidence_ids: list[str] = field(default_factory=list)
    verified_pack_evidence_ids: list[str] = field(default_factory=list)


@dataclass
class BaseAnimationComparisonItem:
    evidence_id: str
    filename: str
    sha256: str
    verification_status: str
    event_name: str
    evaluator_notes: str
    base_video_metadata: dict[str, Any]
    submitted_video_file_id: str | None = None
    submitted_video_filename: str | None = None
    submitted_video_sha256: str | None = None
    submitted_video_metadata: dict[str, Any] = field(default_factory=dict)
    factual_comparison: dict[str, Any] = field(default_factory=dict)
    limitations_notice: str = (
        "Automated inspection compares container/stream technical metadata (duration, resolution, "
        "FPS, codec) only. Camera fidelity, motion fidelity, and retained 3D animation features "
        "are NOT verified automatically and require human side-by-side visual inspection."
    )


def _fingerprint_asset_bytes(
    *,
    filename: str,
    data: bytes,
) -> tuple[str, str, str, str | None, int | None, int | None, dict[str, Any]]:
    ext = PurePosixPath(filename).suffix.lower()
    sha256 = compute_sha256_bytes(data)
    detected_fmt, mime_type = detect_magic_format(data, ext)
    phash: str | None = None
    width: int | None = None
    height: int | None = None
    extra_meta: dict[str, Any] = {}

    if ext in _IMAGE_EXTENSIONS or detected_fmt in ("png", "jpeg", "webp", "bmp", "tiff", "gif"):
        try:
            img, info = decode_and_fingerprint_image(data)
            try:
                phash = info.get("perceptual_hash")
                width = info.get("width")
                height = info.get("height")
                mime_type = info.get("mime_type") or mime_type
                detected_fmt = info.get("image_format") or detected_fmt
                extra_meta["color_mode"] = info.get("color_mode")
            finally:
                img.close()
        except Exception as exc:
            extra_meta["image_decode_warning"] = f"{exc.__class__.__name__}: {exc}"

    return sha256, mime_type, detected_fmt, phash, width, height, extra_meta


def extract_stock_pack_inventory(
    *,
    evidence_id: str,
    original_filename: str,
    original_storage_rel_path: str,
    data: bytes,
    storage: StorageManager,
    settings: Settings | None = None,
) -> tuple[list[ExtractedAssetDraft], dict[str, Any]]:
    """
    Extract file inventory from an official stock pack ZIP (into `evidence/{id}/extracted/`)
    or catalogue a standalone reference asset without ever modifying the original upload.
    """
    cfg = settings or get_settings()
    ext = PurePosixPath(original_filename).suffix.lower()
    drafts: list[ExtractedAssetDraft] = []

    if ext != ".zip":
        sha256, mime_type, detected_fmt, phash, width, height, extra_meta = _fingerprint_asset_bytes(
            filename=original_filename, data=data
        )
        drafts.append(
            ExtractedAssetDraft(
                relative_path=original_filename,
                filename=original_filename,
                storage_path=original_storage_rel_path,
                sha256=sha256,
                perceptual_hash=phash,
                mime_type=mime_type,
                detected_format=detected_fmt,
                size_bytes=len(data),
                width=width,
                height=height,
                metadata=extra_meta,
            )
        )
        summary = {
            "inventory_source": "single_asset_file",
            "total_assets": 1,
            "image_assets": 1 if phash else 0,
        }
        return drafts, summary

    extracted_dir = storage.evidence_extracted_dir(evidence_id)
    extracted_dir.mkdir(parents=True, exist_ok=True)
    skipped: list[str] = []

    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            normalized = info.filename.replace("\\", "/")
            posix = PurePosixPath(normalized)
            if any(p == "__MACOSX" for p in posix.parts) or posix.name in (".DS_Store", "Thumbs.db"):
                skipped.append(normalized)
                continue

            if len(drafts) >= cfg.evidence_max_pack_files:
                break

            target_path = storage.safe_resolve_under(extracted_dir, normalized)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            member_bytes = zf.read(info)
            with target_path.open("xb") as fh:
                fh.write(member_bytes)

            sha256, mime_type, detected_fmt, phash, width, height, extra_meta = _fingerprint_asset_bytes(
                filename=posix.name, data=member_bytes
            )
            rel_storage = target_path.relative_to(storage.root).as_posix()
            drafts.append(
                ExtractedAssetDraft(
                    relative_path=normalized,
                    filename=posix.name,
                    storage_path=rel_storage,
                    sha256=sha256,
                    perceptual_hash=phash,
                    mime_type=mime_type,
                    detected_format=detected_fmt,
                    size_bytes=len(member_bytes),
                    width=width,
                    height=height,
                    metadata=extra_meta,
                )
            )

    summary = {
        "inventory_source": "zip_archive_extraction",
        "total_assets": len(drafts),
        "image_assets": sum(1 for d in drafts if d.perceptual_hash is not None),
        "skipped_os_entries": len(skipped),
    }
    return drafts, summary


def inspect_video_with_ffprobe(video_path: Path) -> dict[str, Any]:
    """
    Run read-only ffprobe inspection on a video asset (official base animation or alpha-map
    proof video) to obtain factual duration, resolution, FPS, codec, and audio stream counts.
    """
    result: dict[str, Any] = {
        "ffprobe_available": False,
        "inspected": False,
    }
    ffprobe_bin = resolve_ffprobe_binary()
    if not ffprobe_bin:
        result["warning"] = "ffprobe binary not available in this runtime environment."
        return result
    try:
        proc = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-show_format",
                "-show_streams",
                "-of",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except FileNotFoundError:
        result["warning"] = "ffprobe binary not available in this runtime environment."
        return result
    except subprocess.TimeoutExpired:
        result["warning"] = "ffprobe timed out while inspecting video."
        return result

    result["ffprobe_available"] = True
    if proc.returncode != 0:
        result["warning"] = (
            f"ffprobe could not parse video container (exit {proc.returncode}): "
            f"{(proc.stderr or '').strip()[:240]}"
        )
        return result

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        result["warning"] = "ffprobe output was not valid JSON."
        return result

    fmt = payload.get("format") or {}
    streams = payload.get("streams") or []
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    duration_sec: float | None = None
    if fmt.get("duration") is not None:
        try:
            duration_sec = round(float(fmt["duration"]), 3)
        except (TypeError, ValueError):
            pass

    fps: float | None = None
    width: int | None = None
    height: int | None = None
    video_codec: str | None = None
    nb_frames: int | None = None

    if video_streams:
        vs = video_streams[0]
        video_codec = vs.get("codec_name")
        width = int(vs["width"]) if vs.get("width") is not None else None
        height = int(vs["height"]) if vs.get("height") is not None else None
        if vs.get("nb_frames") is not None:
            try:
                nb_frames = int(vs["nb_frames"])
            except (TypeError, ValueError):
                pass
        raw_rate = vs.get("avg_frame_rate") or vs.get("r_frame_rate")
        if isinstance(raw_rate, str) and "/" in raw_rate:
            num, den = raw_rate.split("/", 1)
            try:
                if float(den) > 0:
                    fps = round(float(num) / float(den), 3)
            except (TypeError, ValueError):
                pass
        if duration_sec is None and vs.get("duration") is not None:
            try:
                duration_sec = round(float(vs["duration"]), 3)
            except (TypeError, ValueError):
                pass

    bitrate: int | None = None
    if fmt.get("bit_rate") is not None:
        try:
            bitrate = int(fmt["bit_rate"])
        except (TypeError, ValueError):
            pass

    result.update(
        {
            "inspected": True,
            "container_format": fmt.get("format_name"),
            "duration_seconds": duration_sec,
            "width": width,
            "height": height,
            "fps": fps,
            "video_codec": video_codec,
            "video_stream_count": len(video_streams),
            "audio_stream_count": len(audio_streams),
            "frame_count": nb_frames,
            "bitrate_bps": bitrate,
        }
    )
    return result


def match_submission_against_stock_packs(
    db: Session,
    *,
    submission_id: str,
    competition_id: str,
    settings: Settings | None = None,
) -> StockPackMatchSummary:
    """
    Compare a submission's files and Stage 2 extracted images against catalogued official
    stock packs / reference assets for the SAME competition.

    Strictly separates:
    1. Exact cryptographic SHA-256 matches (byte-identical provenance).
    2. Visual similarity candidates (64-bit dHash Hamming distance <= threshold) —
       explicitly marked as non-conclusive candidates requiring human verification.
    """
    cfg = settings or get_settings()
    dhash_threshold = int(cfg.evidence_stock_dhash_threshold)

    packs = list(
        db.scalars(
            select(OrganizerEvidence)
            .where(
                OrganizerEvidence.competition_id == competition_id,
                OrganizerEvidence.evidence_category == EvidenceCategory.OFFICIAL_STOCK_PACK.value,
                OrganizerEvidence.verification_status != EvidenceVerificationStatus.REJECTED.value,
            )
            .order_by(OrganizerEvidence.created_at.desc())
        ).all()
    )
    if not packs:
        return StockPackMatchSummary(
            packs_available=0,
            verified_packs_available=0,
            total_catalogued_assets=0,
        )

    pack_by_id = {p.id: p for p in packs}
    pack_ids = list(pack_by_id.keys())
    verified_pack_ids = [
        p.id for p in packs if p.verification_status == EvidenceVerificationStatus.VERIFIED.value
    ]

    assets = list(
        db.scalars(
            select(OrganizerAssetFile)
            .where(OrganizerAssetFile.evidence_id.in_(pack_ids))
            .order_by(OrganizerAssetFile.relative_path.asc())
        ).all()
    )

    sub_files = list(
        db.scalars(
            select(SubmissionFile).where(SubmissionFile.submission_id == submission_id)
        ).all()
    )
    sub_file_by_id = {f.id: f for f in sub_files}

    latest_s2 = db.scalars(
        select(Stage2Run)
        .where(Stage2Run.submission_id == submission_id)
        .order_by(Stage2Run.run_number.desc())
        .limit(1)
    ).first()
    extracted_images: list[ExtractedImage] = []
    if latest_s2 is not None:
        extracted_images = list(
            db.scalars(
                select(ExtractedImage).where(ExtractedImage.stage2_run_id == latest_s2.id)
            ).all()
        )

    assets_by_sha: dict[str, list[OrganizerAssetFile]] = {}
    image_assets: list[OrganizerAssetFile] = []
    for asset in assets:
        assets_by_sha.setdefault(asset.sha256, []).append(asset)
        if asset.perceptual_hash:
            image_assets.append(asset)

    exact_matches: list[StockMatchRecord] = []
    visual_matches: list[StockMatchRecord] = []
    seen_exact_pairs: set[tuple[str, str | None, str | None]] = set()
    seen_visual_pairs: set[tuple[str, str | None, str | None]] = set()

    # 1. Exact SHA-256 matches against SubmissionFile (original & processed SHA-256)
    for sf in sub_files:
        for sha_val in {sf.sha256, sf.processed_sha256}:
            if not sha_val:
                continue
            for asset in assets_by_sha.get(sha_val, []):
                pair_key = (asset.id, sf.id, None)
                if pair_key in seen_exact_pairs:
                    continue
                seen_exact_pairs.add(pair_key)
                pack = pack_by_id[asset.evidence_id]
                exact_matches.append(
                    StockMatchRecord(
                        match_type="exact_sha256",
                        organizer_evidence_id=pack.id,
                        organizer_evidence_filename=pack.original_filename,
                        organizer_verification_status=pack.verification_status,
                        asset_file_id=asset.id,
                        asset_filename=asset.filename,
                        asset_relative_path=asset.relative_path,
                        asset_sha256=asset.sha256,
                        submission_file_id=sf.id,
                        submission_filename=sf.processed_filename or sf.original_filename,
                        extracted_image_id=None,
                        matched_sha256=sha_val,
                        hamming_distance=0,
                        provenance_note=(
                            f"Byte-identical SHA-256 match between submitted file "
                            f"'{sf.original_filename}' and official asset '{asset.relative_path}' "
                            f"(pack '{pack.original_filename}', status={pack.verification_status})."
                        ),
                    )
                )

    # 2. Exact SHA-256 & separate visual similarity (dHash) matches against Stage 2 ExtractedImages
    for img in extracted_images:
        parent_sf = sub_file_by_id.get(img.parent_file_id)
        parent_name = (
            (parent_sf.processed_filename or parent_sf.original_filename)
            if parent_sf
            else img.source_description
        )
        matched_asset_ids_exact_for_img: set[str] = set()

        for asset in assets_by_sha.get(img.sha256, []):
            pair_key = (asset.id, img.parent_file_id, img.id)
            if pair_key in seen_exact_pairs:
                continue
            seen_exact_pairs.add(pair_key)
            matched_asset_ids_exact_for_img.add(asset.id)
            pack = pack_by_id[asset.evidence_id]
            exact_matches.append(
                StockMatchRecord(
                    match_type="exact_sha256",
                    organizer_evidence_id=pack.id,
                    organizer_evidence_filename=pack.original_filename,
                    organizer_verification_status=pack.verification_status,
                    asset_file_id=asset.id,
                    asset_filename=asset.filename,
                    asset_relative_path=asset.relative_path,
                    asset_sha256=asset.sha256,
                    submission_file_id=img.parent_file_id,
                    submission_filename=parent_name,
                    extracted_image_id=img.id,
                    matched_sha256=img.sha256,
                    hamming_distance=0,
                    provenance_note=(
                        f"Byte-identical SHA-256 match between extracted image '{img.id}' "
                        f"(from '{parent_name}') and official asset '{asset.relative_path}'."
                    ),
                )
            )

        # Visual similarity (dHash) strictly separated from exact SHA-256 matches
        if img.perceptual_hash:
            for asset in image_assets:
                if asset.id in matched_asset_ids_exact_for_img or not asset.perceptual_hash:
                    continue
                try:
                    dist = hamming_distance(img.perceptual_hash, asset.perceptual_hash)
                except ValueError:
                    continue
                if dist <= dhash_threshold:
                    pair_key = (asset.id, img.parent_file_id, img.id)
                    if pair_key in seen_visual_pairs:
                        continue
                    seen_visual_pairs.add(pair_key)
                    pack = pack_by_id[asset.evidence_id]
                    visual_matches.append(
                        StockMatchRecord(
                            match_type="visual_similarity_dhash",
                            organizer_evidence_id=pack.id,
                            organizer_evidence_filename=pack.original_filename,
                            organizer_verification_status=pack.verification_status,
                            asset_file_id=asset.id,
                            asset_filename=asset.filename,
                            asset_relative_path=asset.relative_path,
                            asset_sha256=asset.sha256,
                            submission_file_id=img.parent_file_id,
                            submission_filename=parent_name,
                            extracted_image_id=img.id,
                            matched_sha256=None,
                            hamming_distance=dist,
                            provenance_note=(
                                f"Perceptual dHash similarity candidate (Hamming distance={dist}/64) "
                                f"between extracted image '{img.id}' and official asset '{asset.relative_path}'. "
                                "Visual similarity does NOT establish usage without human inspection."
                            ),
                        )
                    )

    distinct_exact = sorted({m.asset_file_id for m in exact_matches})
    distinct_verified_exact = sorted(
        {
            m.asset_file_id
            for m in exact_matches
            if m.organizer_verification_status == EvidenceVerificationStatus.VERIFIED.value
        }
    )
    distinct_visual = sorted({m.asset_file_id for m in visual_matches})

    return StockPackMatchSummary(
        packs_available=len(packs),
        verified_packs_available=len(verified_pack_ids),
        total_catalogued_assets=len(assets),
        exact_sha256_matches=exact_matches,
        visual_similarity_matches=visual_matches,
        distinct_exact_asset_ids=distinct_exact,
        distinct_verified_exact_asset_ids=distinct_verified_exact,
        distinct_visual_candidate_asset_ids=distinct_visual,
        pack_evidence_ids=pack_ids,
        verified_pack_evidence_ids=verified_pack_ids,
    )


def build_base_animation_comparisons(
    db: Session,
    *,
    competition_id: str,
    submission_id: str | None = None,
    storage: StorageManager | None = None,
) -> list[BaseAnimationComparisonItem]:
    """
    Build comparison workspace records pairing official base animations for a competition
    with a submitted animation file (if `submission_id` is supplied).

    Strictly reports ONLY factual metadata deltas (duration, resolution, FPS, codec) and
    explicitly disclaims automated camera/motion/feature retention verification.
    """
    base_items = list(
        db.scalars(
            select(OrganizerEvidence)
            .where(
                OrganizerEvidence.competition_id == competition_id,
                OrganizerEvidence.evidence_category == EvidenceCategory.OFFICIAL_BASE_ANIMATION.value,
                OrganizerEvidence.verification_status != EvidenceVerificationStatus.REJECTED.value,
            )
            .order_by(OrganizerEvidence.created_at.desc())
        ).all()
    )
    if not base_items:
        return []

    primary_sub_video: SubmissionFile | None = None
    sub_video_meta: dict[str, Any] = {}
    if submission_id:
        sub_files = list(
            db.scalars(
                select(SubmissionFile)
                .where(SubmissionFile.submission_id == submission_id)
                .order_by(SubmissionFile.size_bytes.desc())
            ).all()
        )
        videos = [
            f
            for f in sub_files
            if f.file_category == "video"
            or f.original_extension.lower() in (".mp4", ".mov", ".mkv", ".webm", ".avi")
        ]
        if videos:
            primary_sub_video = videos[0]
            raw_meta = (
                dict(primary_sub_video.metadata_json)
                if isinstance(primary_sub_video.metadata_json, dict)
                else {}
            )
            sub_video_meta = {
                "duration_seconds": raw_meta.get("duration_seconds"),
                "width": raw_meta.get("width"),
                "height": raw_meta.get("height"),
                "fps": raw_meta.get("fps"),
                "video_codec": raw_meta.get("video_codec") or raw_meta.get("codec"),
                "audio_stream_count": raw_meta.get("audio_stream_count"),
            }
            # Read-only ffprobe fallback if Stage 1 metadata didn't populate all video fields
            if storage is not None and sub_video_meta.get("duration_seconds") is None:
                for area_dir, rel_path in (
                    (storage.submission_stage1_dir(submission_id), primary_sub_video.processed_path),
                    (storage.submission_original_dir(submission_id), primary_sub_video.original_path),
                ):
                    if not rel_path:
                        continue
                    try:
                        disk_path = storage.safe_resolve_under(area_dir, rel_path)
                        if disk_path.is_file():
                            probed = inspect_video_with_ffprobe(disk_path)
                            if probed.get("inspected"):
                                sub_video_meta.update(probed)
                                break
                    except Exception:
                        continue

    comparisons: list[BaseAnimationComparisonItem] = []
    for base in base_items:
        base_meta = (
            (base.metadata_json or {}).get("video_inspection")
            if isinstance(base.metadata_json, dict)
            else None
        ) or {}

        factual: dict[str, Any] = {}
        if primary_sub_video is not None:
            b_dur = base_meta.get("duration_seconds")
            s_dur = sub_video_meta.get("duration_seconds")
            if b_dur is not None and s_dur is not None:
                try:
                    factual["duration_delta_seconds"] = round(float(s_dur) - float(b_dur), 3)
                except (TypeError, ValueError):
                    pass
            b_w, b_h = base_meta.get("width"), base_meta.get("height")
            s_w, s_h = sub_video_meta.get("width"), sub_video_meta.get("height")
            if all(v is not None for v in (b_w, b_h, s_w, s_h)):
                factual["base_resolution"] = f"{b_w}x{b_h}"
                factual["submitted_resolution"] = f"{s_w}x{s_h}"
                factual["resolution_matches"] = (int(b_w) == int(s_w) and int(b_h) == int(s_h))
            b_fps, s_fps = base_meta.get("fps"), sub_video_meta.get("fps")
            if b_fps is not None and s_fps is not None:
                factual["base_fps"] = b_fps
                factual["submitted_fps"] = s_fps
                factual["fps_delta"] = round(float(s_fps) - float(b_fps), 3)
            factual["camera_fidelity_verified"] = False
            factual["motion_fidelity_verified"] = False
            factual["feature_retention_verified"] = False

        comparisons.append(
            BaseAnimationComparisonItem(
                evidence_id=base.id,
                filename=base.original_filename,
                sha256=base.sha256,
                verification_status=base.verification_status,
                event_name=base.event_name,
                evaluator_notes=base.evaluator_notes or "",
                base_video_metadata=base_meta,
                submitted_video_file_id=primary_sub_video.id if primary_sub_video else None,
                submitted_video_filename=(
                    (primary_sub_video.processed_filename or primary_sub_video.original_filename)
                    if primary_sub_video
                    else None
                ),
                submitted_video_sha256=primary_sub_video.sha256 if primary_sub_video else None,
                submitted_video_metadata=sub_video_meta,
                factual_comparison=factual,
            )
        )

    return comparisons
