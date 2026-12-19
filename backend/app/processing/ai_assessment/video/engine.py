import json
from pathlib import Path
import shutil
import statistics
import subprocess
import tempfile
from typing import Any

import numpy as np
from PIL import Image

from app.core.binaries import resolve_ffmpeg_binary, resolve_ffprobe_binary
from app.core.config import Settings, get_settings
from app.models.stage5 import AssessmentStatus
from app.processing.ai_assessment.base import BaseAssessmentEngine
from app.processing.ai_assessment.confidence import evaluate_evidence_sufficiency
from app.processing.ai_assessment.image.engine import ImageAssessmentEngine
from app.processing.ai_assessment.metadata.inspector import detect_ai_markers_in_text
from app.processing.ai_assessment.models import (
    AssessmentContext,
    DetectorInfo,
    EngineDescriptor,
    EvidenceRecord,
    FileAssessmentResult,
    MetricRecord,
    NOT_ASSESSABLE_MESSAGE,
    utc_now,
)
from app.processing.ai_assessment.provenance.c2pa import inspect_c2pa_and_iptc_bytes
from app.processing.ai_assessment.scoring import aggregate_metrics, summarize_scoring_groups
from app.processing.image_extraction.hashing import compute_dhash, hamming_distance

SUPPORTED_VIDEO_FORMATS = frozenset({"mp4", "mov", "avi", "mkv", "webm", "mpeg", "wmv", "flv"})


def _parse_fps(rate_str: str | None) -> float | None:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return None
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 3) if d > 0 else None
        except ValueError:
            return None
    try:
        return round(float(rate_str), 3)
    except ValueError:
        return None


def _probe_video_metadata(file_path: Path, timeout: int = 20) -> tuple[bool, dict[str, Any], str | None]:
    """Read-only ffprobe inspection for codec, resolution, fps, duration, and container tags."""
    ffprobe_bin = resolve_ffprobe_binary()
    if not ffprobe_bin:
        return False, {}, "ffprobe binary is not installed."
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(file_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return False, {}, "ffprobe binary is not installed."
    except subprocess.TimeoutExpired:
        return False, {}, "ffprobe inspection timed out."

    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or "ffprobe failed to decode video container"
        return False, {}, err[:400]

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return False, {}, "ffprobe returned invalid JSON."

    fmt = payload.get("format") or {}
    streams = payload.get("streams") or []
    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]
    if not vstreams:
        return False, {"format": fmt}, "No decodable video stream found in container."

    vs = vstreams[0]
    tags: dict[str, str] = {}
    for src in (fmt.get("tags") or {}, vs.get("tags") or {}):
        for k, v in src.items():
            tags[str(k)] = str(v)

    duration = None
    for cand in (fmt.get("duration"), vs.get("duration")):
        if cand is not None:
            try:
                duration = float(cand)
                break
            except (TypeError, ValueError):
                continue

    meta = {
        "container_format": fmt.get("format_name"),
        "duration_seconds": round(duration, 3) if duration is not None else None,
        "bit_rate": int(fmt["bit_rate"]) if str(fmt.get("bit_rate", "")).isdigit() else None,
        "video_codec": vs.get("codec_name"),
        "video_profile": vs.get("profile"),
        "width": vs.get("width"),
        "height": vs.get("height"),
        "fps": _parse_fps(vs.get("avg_frame_rate") or vs.get("r_frame_rate")),
        "pix_fmt": vs.get("pix_fmt"),
        "audio_stream_count": len(astreams),
        "audio_codec": astreams[0].get("codec_name") if astreams else None,
        "tags": tags,
    }
    return True, meta, None


def _extract_representative_frames(
    file_path: Path,
    out_dir: Path,
    *,
    duration_seconds: float | None,
    interval_seconds: float,
    max_frames: int,
    timeout: int = 45,
) -> list[tuple[float, Path]]:
    """
    Extract representative PNG frames at calculated timestamps using ffmpeg without
    decoding every single frame of long videos.
    """
    if duration_seconds is not None and duration_seconds > 0.2:
        effective_interval = max(interval_seconds, duration_seconds / float(max_frames))
        timestamps: list[float] = []
        t = min(0.25, duration_seconds * 0.1)
        while t < duration_seconds and len(timestamps) < max_frames:
            timestamps.append(round(t, 3))
            t += effective_interval
        if len(timestamps) == 1 and duration_seconds > 0.5:
            timestamps.append(round(duration_seconds * 0.65, 3))
    else:
        timestamps = [0.0, 0.5, 1.0]

    ffmpeg_bin = resolve_ffmpeg_binary()
    if not ffmpeg_bin:
        return []

    extracted: list[tuple[float, Path]] = []
    for idx, ts in enumerate(timestamps[:max_frames], start=1):
        frame_path = out_dir / f"frame_{idx:03d}.png"
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{ts:.3f}",
            "-i",
            str(file_path),
            "-frames:v",
            "1",
            "-y",
            str(frame_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=max(10, timeout // max(1, len(timestamps))),
                check=False,
            )
            if proc.returncode == 0 and frame_path.is_file() and frame_path.stat().st_size > 0:
                extracted.append((ts, frame_path))
        except Exception:
            continue

    # Fallback: if seek-based extraction yielded nothing on a very short video, grab first frames via fps filter
    if not extracted:
        pattern = str(out_dir / "fallback_%03d.png")
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(file_path),
            "-vf",
            "fps=2",
            "-frames:v",
            str(min(max_frames, 6)),
            "-y",
            pattern,
        ]
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
            for idx, fp in enumerate(sorted(out_dir.glob("fallback_*.png"))):
                extracted.append((round(idx * 0.5, 3), fp))
        except Exception:
            pass

    return extracted


def _analyze_temporal_consistency(
    unique_frames: list[tuple[float, Path]],
) -> tuple[list[MetricRecord], list[EvidenceRecord], dict[str, Any]]:
    """
    Evaluate frame-to-frame temporal consistency across consecutive non-duplicate frames:
    - Mean absolute luminance difference (scene change vs smooth continuity)
    - High-frequency residual instability (flicker/shimmer common in frame-inconsistent synthesis)
    """
    if len(unique_frames) < 2:
        return [], [], {"frame_pairs_evaluated": 0}

    prev_gray: np.ndarray | None = None
    prev_hf_std: float | None = None
    frame_diffs: list[float] = []
    hf_jumps: list[float] = []
    notable_transitions: list[dict[str, Any]] = []

    for ts, fp in unique_frames:
        with Image.open(fp) as img:
            gray = np.asarray(
                img.convert("L").resize((256, 256), Image.Resampling.BILINEAR),
                dtype=np.float64,
            )
        lap = (
            4.0 * gray[1:-1, 1:-1]
            - gray[:-2, 1:-1]
            - gray[2:, 1:-1]
            - gray[1:-1, :-2]
            - gray[1:-1, 2:]
        )
        hf_std = float(np.std(lap))

        if prev_gray is not None and prev_hf_std is not None:
            mad = float(np.mean(np.abs(gray - prev_gray)))
            hf_rel_jump = abs(hf_std - prev_hf_std) / (max(prev_hf_std, hf_std) + 1e-6)
            frame_diffs.append(mad)
            hf_jumps.append(hf_rel_jump)
            if hf_rel_jump > 0.45 and mad < 35.0:
                notable_transitions.append(
                    {
                        "timestamp_seconds": ts,
                        "luminance_mad": round(mad, 2),
                        "hf_texture_jump_ratio": round(hf_rel_jump, 3),
                    }
                )
        prev_gray = gray
        prev_hf_std = hf_std

    mean_mad = float(np.mean(frame_diffs)) if frame_diffs else 0.0
    mean_hf_jump = float(np.mean(hf_jumps)) if hf_jumps else 0.0
    max_hf_jump = float(np.max(hf_jumps)) if hf_jumps else 0.0

    metrics: list[MetricRecord] = []
    evidence: list[EvidenceRecord] = []

    if mean_hf_jump > 0.35 or len(notable_transitions) >= 2:
        temp_score = min(64.0, 40.0 + mean_hf_jump * 35.0)
        temp_interp = (
            "Noticeable frame-to-frame high-frequency texture instability observed without "
            "major scene cuts; may indicate generative temporal shimmer, compression artefacts, "
            "or stylized post-processing effects."
        )
        for tr in notable_transitions[:4]:
            evidence.append(
                EvidenceRecord(
                    evidence_type="temporal_texture_instability",
                    evidence_description=(
                        f"High-frequency detail jump ({tr['hf_texture_jump_ratio']:.2f}) "
                        f"during modest luminance change (MAD={tr['luminance_mad']:.1f}) "
                        f"around t={tr['timestamp_seconds']:.2f}s."
                    ),
                    severity="notice",
                    file_location=f"t={tr['timestamp_seconds']:.2f}s",
                    video_timestamp_seconds=tr["timestamp_seconds"],
                    technical_details=tr,
                )
            )
    else:
        temp_score = 20.0
        temp_interp = "Frame-to-frame luminance and high-frequency detail transitions appear consistent."

    metrics.append(
        MetricRecord(
            metric_name="temporal_hf_consistency",
            metric_category="temporal_consistency",
            correlation_group="video_temporal_consistency",
            metric_value_num=round(mean_hf_jump, 3),
            metric_unit="rel_hf_delta",
            indicator_score=round(temp_score, 2),
            weight=0.9,
            metric_interpretation=temp_interp,
            evidence_description=(
                f"Evaluated {len(frame_diffs)} consecutive unique frame pair(s): "
                f"mean luminance MAD={mean_mad:.2f}, mean HF delta={mean_hf_jump:.3f}, "
                f"max HF delta={max_hf_jump:.3f}."
            ),
            reliability="medium",
            limitations=(
                "Motion blur, camera focus shifts, strobe lighting, VFX transitions, and "
                "variable-bitrate compression can also induce frame-to-frame HF variance."
            ),
            detector_version="local_video_temporal_1.0.0",
            contributes_to_score=True,
            details={
                "frame_pairs_evaluated": len(frame_diffs),
                "mean_luminance_mad": round(mean_mad, 3),
                "mean_hf_jump": round(mean_hf_jump, 3),
                "max_hf_jump": round(max_hf_jump, 3),
                "notable_transitions": notable_transitions,
            },
        )
    )

    return metrics, evidence, {
        "frame_pairs_evaluated": len(frame_diffs),
        "mean_luminance_mad": round(mean_mad, 3),
        "mean_hf_jump": round(mean_hf_jump, 3),
        "notable_transitions": notable_transitions,
    }


class VideoAssessmentEngine(BaseAssessmentEngine):
    """
    File-specific Video AI-Generation Assessment Engine.

    Implements:
    - Container/codec/encoding metadata & C2PA/AI-tool provenance inspection via ffprobe
    - Interval-based representative frame extraction with duplicate-frame filtering (dHash)
    - Frame-level analysis delegated to ImageAssessmentEngine with timestamp tracking
    - Temporal consistency analysis across consecutive unique frames
    - Robust multi-frame aggregation (a single high-scoring frame never marks the whole video >70%)
    """

    engine_name = "video_forensics_engine"
    display_name = "Video & Temporal Forensics Engine"
    engine_version = "1.0.0"

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        image_engine: ImageAssessmentEngine | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.image_engine = image_engine or ImageAssessmentEngine(settings=self.settings)

    def supported_formats(self) -> set[str]:
        return set(SUPPORTED_VIDEO_FORMATS)

    def describe(self) -> EngineDescriptor:
        has_ffmpeg = (
            resolve_ffmpeg_binary(self.settings) is not None
            and resolve_ffprobe_binary(self.settings) is not None
        )
        return EngineDescriptor(
            engine_name=self.engine_name,
            display_name=self.display_name,
            engine_version=self.engine_version,
            supported_file_types=sorted(SUPPORTED_VIDEO_FORMATS),
            availability="available" if has_ffmpeg else "unavailable",
            configuration_status=(
                "FFmpeg/FFprobe available for frame extraction, metadata probing, and temporal analysis."
                if has_ffmpeg
                else "FFmpeg/FFprobe binaries missing; video assessment unavailable."
            ),
            external_service_used=self.image_engine.describe().external_service_used,
            techniques=[
                "FFprobe video/audio codec, resolution, FPS, duration, and container tag inspection",
                "Read-only container provenance/C2PA/AI-generator tag scan",
                "Interval-based representative frame extraction with dHash duplicate frame skipping",
                "Delegated frame-level image-forensics assessment with timestamp tracking",
                "Inter-frame temporal luminance & high-frequency texture consistency analysis",
            ],
            known_limitations=[
                "Video compression (H.264/H.265/VP9/AV1) heavily alters pixel-level image forensics.",
                "Cannot reliably separate AI-assisted VFX/post-processing from full AI video generation without explicit provenance.",
                "A single anomalous frame does NOT establish that the entire video is AI-generated.",
                "Composite indicator scores are not calibrated probabilities and require human review.",
            ],
        )

    def assess(self, context: AssessmentContext) -> FileAssessmentResult:
        started = utc_now()
        fmt = (context.detected_format or "video").lower()

        if context.size_bytes > context.max_file_size_bytes:
            return FileAssessmentResult(
                file_id=context.file_id,
                filename=context.filename,
                relative_path=context.relative_path,
                file_type=fmt,
                file_category="video",
                engine_used=self.engine_name,
                engine_version=self.engine_version,
                assessment_status=AssessmentStatus.NOT_ASSESSABLE,
                evidence_sufficiency=AssessmentStatus.NOT_ASSESSABLE,
                sufficiency_reason="Video exceeds configured maximum assessment file size.",
                summary_message=NOT_ASSESSABLE_MESSAGE,
                limitations=["Video file size exceeded safety cap."],
                started_at=started,
                completed_at=utc_now(),
            )

        if context.is_corrupted or not context.file_path.is_file():
            return FileAssessmentResult(
                file_id=context.file_id,
                filename=context.filename,
                relative_path=context.relative_path,
                file_type=fmt,
                file_category="video",
                engine_used=self.engine_name,
                engine_version=self.engine_version,
                assessment_status=AssessmentStatus.ASSESSMENT_FAILED,
                evidence_sufficiency=AssessmentStatus.ASSESSMENT_FAILED,
                sufficiency_reason="Video file is corrupted or missing.",
                summary_message="Assessment failed: video file could not be read.",
                error_message=context.corrupted_reason or "Corrupted or missing video.",
                limitations=["A failed assessment is NOT a negative AI-generation result."],
                started_at=started,
                completed_at=utc_now(),
            )

        ok, vmeta, probe_err = _probe_video_metadata(
            context.file_path, timeout=min(30, context.per_file_timeout_seconds)
        )
        if not ok:
            return FileAssessmentResult(
                file_id=context.file_id,
                filename=context.filename,
                relative_path=context.relative_path,
                file_type=fmt,
                file_category="video",
                engine_used=self.engine_name,
                engine_version=self.engine_version,
                assessment_status=AssessmentStatus.ASSESSMENT_FAILED,
                evidence_sufficiency=AssessmentStatus.ASSESSMENT_FAILED,
                sufficiency_reason="FFprobe could not decode video container or streams.",
                summary_message="Assessment failed: unreadable or corrupted video stream.",
                error_message=probe_err,
                limitations=["A failed assessment is NOT a negative AI-generation result."],
                started_at=started,
                completed_at=utc_now(),
            )

        metrics: list[MetricRecord] = []
        evidence: list[EvidenceRecord] = []
        techniques: list[str] = [
            "FFprobe Container & Stream Metadata Inspection",
            "Read-only Container Provenance Scan",
            "Representative Frame Extraction & Duplicate Filtering",
            "Frame-Level Image Forensics Delegation",
            "Temporal Consistency Analysis",
        ]
        limitations: list[str] = [
            "Video compression alters high-frequency image forensics; interpret frame scores cautiously.",
            "Cannot definitively distinguish AI-generated frames, AI-assisted VFX, and conventional post-processing without provenance metadata.",
            "A single high-scoring frame never marks the entire video as AI-generated.",
        ]
        detectors: list[DetectorInfo] = [
            DetectorInfo(
                detector_name="local_video_forensics_suite",
                model_version=self.engine_version,
                architecture="FFprobe metadata + interval frame sampling + dHash dedup + ImageAssessmentEngine + temporal HF delta",
                intended_use="Multi-frame video triage and temporal consistency screening",
                supported_formats=sorted(SUPPORTED_VIDEO_FORMATS),
                deployment_mode="local_forensic",
                is_calibrated_probability=False,
                configured=True,
                interpretation="Extracted representative frames and evaluated container/temporal indicators.",
                known_limitations=list(limitations),
            )
        ]

        # 1. Inspect video container metadata & provenance
        ai_tag_hits: list[str] = []
        for k, v in (vmeta.get("tags") or {}).items():
            for hit in detect_ai_markers_in_text(v, source_label=f"Video tag '{k}'"):
                if hit not in ai_tag_hits:
                    ai_tag_hits.append(hit)

        try:
            with context.file_path.open("rb") as fh:
                head_tail = fh.read(2 * 1024 * 1024)
            prov = inspect_c2pa_and_iptc_bytes(head_tail)
            for a in prov.c2pa_ai_assertions + prov.iptc_digital_source_types:
                if a not in ai_tag_hits:
                    ai_tag_hits.append(a)
        except OSError:
            prov = None

        has_direct_ai_prov = bool(ai_tag_hits)
        if has_direct_ai_prov:
            metrics.append(
                MetricRecord(
                    metric_name="video_ai_provenance_metadata",
                    metric_category="metadata_provenance",
                    correlation_group="ai_provenance_metadata",
                    metric_value_text="; ".join(ai_tag_hits[:4]),
                    indicator_score=84.0,
                    weight=2.2,
                    metric_interpretation=(
                        "Video container metadata/provenance references a generative AI tool or "
                        "IPTC/C2PA algorithmic media declaration."
                    ),
                    evidence_description="; ".join(ai_tag_hits[:4]),
                    reliability="high",
                    limitations="Container metadata can be edited or inherited during re-encoding.",
                    detector_version="local_video_metadata_1.0.0",
                    contributes_to_score=True,
                    details={"ai_tag_hits": ai_tag_hits, "video_metadata": vmeta},
                )
            )
            for hit in ai_tag_hits:
                evidence.append(
                    EvidenceRecord(
                        evidence_type="video_ai_provenance_tag",
                        evidence_description=hit,
                        severity="high_indicator",
                        file_location="container_metadata",
                        supporting_metadata=vmeta.get("tags") or {},
                    )
                )
        else:
            meta_desc = (
                f"Codec={vmeta.get('video_codec')}, "
                f"{vmeta.get('width')}x{vmeta.get('height')}, "
                f"fps={vmeta.get('fps')}, duration={vmeta.get('duration_seconds')}s"
            )
            metrics.append(
                MetricRecord(
                    metric_name="video_stream_metadata",
                    metric_category="metadata_provenance",
                    correlation_group="observational_metadata",
                    metric_value_text=meta_desc,
                    indicator_score=None,
                    weight=0.0,
                    metric_interpretation=(
                        "No generative-AI provenance tags found in video container metadata. "
                        "Absence of metadata is normal and not evidence of AI generation."
                    ),
                    evidence_description=meta_desc,
                    reliability="observational",
                    limitations="Re-encoding with FFmpeg/editors commonly strips original creation tags.",
                    detector_version="local_video_metadata_1.0.0",
                    contributes_to_score=False,
                    details=vmeta,
                )
            )

        # 2. Extract frames into isolated temporary workspace and ALWAYS clean up
        context.temp_dir.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix="stage5_video_", dir=str(context.temp_dir)))
        frame_findings: list[dict[str, Any]] = []
        duplicate_frames_skipped = 0
        temporal_summary: dict[str, Any] = {}
        try:
            raw_frames = _extract_representative_frames(
                context.file_path,
                work_dir,
                duration_seconds=vmeta.get("duration_seconds"),
                interval_seconds=self.settings.ai_assessment_video_frame_interval_seconds,
                max_frames=self.settings.ai_assessment_video_max_frames,
                timeout=max(20, context.per_file_timeout_seconds - 10),
            )

            # Deduplicate near-identical frames using 64-bit dHash
            unique_frames: list[tuple[float, Path]] = []
            seen_hashes: list[str] = []
            for ts, fp in raw_frames:
                try:
                    with Image.open(fp) as im:
                        dhash = compute_dhash(im)
                    if any(hamming_distance(dhash, prev) <= 2 for prev in seen_hashes):
                        duplicate_frames_skipped += 1
                        continue
                    seen_hashes.append(dhash)
                    unique_frames.append((ts, fp))
                except Exception:
                    continue

            # Analyse each unique frame via ImageAssessmentEngine
            assessed_frame_scores: list[tuple[float, float]] = []
            for idx, (ts, fp) in enumerate(unique_frames, start=1):
                f_res = self.image_engine.assess_image_path(
                    file_path=fp,
                    file_id=context.file_id,
                    filename=f"{context.filename}@t={ts:.2f}s",
                    relative_path=f"{context.relative_path}#t={ts:.2f}s",
                    detected_format="png",
                    file_location=f"frame_{idx} (t={ts:.2f}s)",
                )
                frame_findings.append(
                    {
                        "frame_index": idx,
                        "timestamp_seconds": ts,
                        "status": f_res.assessment_status.value,
                        "overall_score": f_res.overall_score,
                        "classification": f_res.classification.value if f_res.classification else None,
                        "red_flag": f_res.red_flag,
                        "summary": f_res.summary_message,
                    }
                )
                if f_res.assessment_status == AssessmentStatus.ASSESSED and f_res.overall_score is not None:
                    assessed_frame_scores.append((ts, f_res.overall_score))
                    if f_res.overall_score > self.settings.ai_assessment_red_flag_threshold:
                        evidence.append(
                            EvidenceRecord(
                                evidence_type="video_frame_high_indicator",
                                evidence_description=(
                                    f"Frame at t={ts:.2f}s received elevated image indicator "
                                    f"score {f_res.overall_score:.1f}%. Single-frame elevation "
                                    "alone does not establish full-video AI generation."
                                ),
                                severity="warning",
                                file_location=f"frame_{idx} (t={ts:.2f}s)",
                                video_timestamp_seconds=ts,
                                technical_details={"frame_score": f_res.overall_score},
                            )
                        )

            # Temporal consistency across unique frames
            temp_metrics, temp_evidence, temporal_summary = _analyze_temporal_consistency(unique_frames)
            metrics.extend(temp_metrics)
            evidence.extend(temp_evidence)

            # Robust frame-level aggregation: median-anchored so ONE outlier frame NEVER red-flags the whole video
            if assessed_frame_scores:
                scores_only = [s for _, s in assessed_frame_scores]
                median_score = float(statistics.median(scores_only))
                mean_score = float(statistics.mean(scores_only))
                max_score = float(max(scores_only))
                high_frames = [ts for ts, s in assessed_frame_scores if s > self.settings.ai_assessment_red_flag_threshold]

                # If only 1 frame out of >=2 is high, anchor firmly to median so single frame cannot trigger red flag
                if len(assessed_frame_scores) >= 2 and len(high_frames) == 1:
                    robust_frame_score = round(median_score, 2)
                    interp_note = (
                        f"Only 1 of {len(assessed_frame_scores)} unique frames scored above "
                        f"{self.settings.ai_assessment_red_flag_threshold:.0f}% (at t={high_frames[0]:.2f}s); "
                        "using median-anchored aggregation so a single anomalous frame cannot "
                        "classify the entire video as AI-generated."
                    )
                else:
                    robust_frame_score = round(0.65 * median_score + 0.35 * mean_score, 2)
                    interp_note = (
                        f"Aggregated across {len(assessed_frame_scores)} unique assessed frame(s) "
                        f"(median={median_score:.1f}%, mean={mean_score:.1f}%, max={max_score:.1f}%)."
                    )

                metrics.append(
                    MetricRecord(
                        metric_name="video_frames_composite_indicator",
                        metric_category="frame_forensics",
                        correlation_group="video_frame_forensics",
                        metric_value_num=robust_frame_score,
                        metric_unit="%",
                        indicator_score=robust_frame_score,
                        weight=1.2,
                        metric_interpretation=interp_note,
                        evidence_description=(
                            f"Analysed {len(assessed_frame_scores)} unique frame(s) "
                            f"({duplicate_frames_skipped} duplicate/near-duplicate frame(s) skipped)."
                        ),
                        reliability="medium" if len(assessed_frame_scores) >= 2 else "low",
                        limitations=(
                            "Video frames undergo lossy video encoding; frame-level indicators "
                            "reflect post-codec pixels and cannot separate VFX from generative synthesis alone."
                        ),
                        detector_version=f"{self.image_engine.engine_name}:{self.image_engine.engine_version}",
                        contributes_to_score=len(assessed_frame_scores) >= 2 or has_direct_ai_prov,
                        details={
                            "assessed_frame_count": len(assessed_frame_scores),
                            "duplicate_frames_skipped": duplicate_frames_skipped,
                            "median_frame_score": round(median_score, 2),
                            "mean_frame_score": round(mean_score, 2),
                            "max_frame_score": round(max_score, 2),
                            "high_scoring_timestamps": high_frames,
                        },
                    )
                )
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

        agg = aggregate_metrics(
            metrics,
            red_flag_threshold=self.settings.ai_assessment_red_flag_threshold,
            has_direct_ai_provenance=has_direct_ai_prov,
        )

        # Require at least 2 unique assessed frames + temporal analysis OR direct AI provenance
        domain_note = ""
        if len(frame_findings) < 2 and not has_direct_ai_prov:
            domain_note = (
                "Fewer than 2 distinct non-duplicate frames could be meaningfully assessed "
                "(video may be static, blank, or too short)."
            )
            limitations.append(domain_note)

        sufficiency = evaluate_evidence_sufficiency(
            metrics=metrics,
            aggregation=agg,
            min_independent_groups=2,
            allow_single_high_reliability=True,
            domain_note=domain_note,
        )

        if not sufficiency.allow_score:
            return FileAssessmentResult(
                file_id=context.file_id,
                filename=context.filename,
                relative_path=context.relative_path,
                file_type=fmt,
                file_category="video",
                engine_used=self.engine_name,
                engine_version=self.engine_version,
                assessment_status=AssessmentStatus.INSUFFICIENT_EVIDENCE,
                evidence_sufficiency=AssessmentStatus.INSUFFICIENT_EVIDENCE,
                sufficiency_reason=sufficiency.reason,
                overall_score=None,
                score_type=None,
                is_calibrated_probability=False,
                classification=None,
                red_flag=False,
                red_flag_warning=None,
                techniques_used=techniques,
                metrics=metrics,
                evidence=evidence,
                detectors=detectors,
                limitations=limitations,
                summary_message=f"Insufficient video evidence to compute a defensible score: {sufficiency.reason}",
                metadata={
                    "video_metadata": vmeta,
                    "frame_findings": frame_findings,
                    "duplicate_frames_skipped": duplicate_frames_skipped,
                    "temporal_summary": temporal_summary,
                },
                started_at=started,
                completed_at=utc_now(),
            )

        summary_msg = (
            f"Video composite indicator {agg.overall_score:.1f}% "
            f"({agg.classification.value if agg.classification else 'unclassified'}) across "
            f"{len(frame_findings)} unique frame(s) and temporal analysis."
        )
        if agg.red_flag and agg.red_flag_warning:
            summary_msg = f"{agg.red_flag_warning} ({summary_msg})"

        return FileAssessmentResult(
            file_id=context.file_id,
            filename=context.filename,
            relative_path=context.relative_path,
            file_type=fmt,
            file_category="video",
            engine_used=self.engine_name,
            engine_version=self.engine_version,
            assessment_status=AssessmentStatus.ASSESSED,
            evidence_sufficiency=AssessmentStatus.ASSESSED,
            sufficiency_reason=sufficiency.reason,
            overall_score=agg.overall_score,
            score_type=agg.score_type,
            is_calibrated_probability=agg.is_calibrated_probability,
            classification=agg.classification,
            red_flag=agg.red_flag,
            red_flag_warning=agg.red_flag_warning,
            techniques_used=techniques,
            metrics=metrics,
            evidence=evidence,
            detectors=detectors,
            limitations=limitations,
            summary_message=summary_msg,
            metadata={
                "video_metadata": vmeta,
                "frame_findings": frame_findings,
                "duplicate_frames_skipped": duplicate_frames_skipped,
                "temporal_summary": temporal_summary,
                "scoring_groups": summarize_scoring_groups(agg),
                "scoring_notes": agg.scoring_notes,
            },
            started_at=started,
            completed_at=utc_now(),
        )
