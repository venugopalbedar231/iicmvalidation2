from dataclasses import dataclass, field
from pathlib import Path
import hashlib
import json
import subprocess
from typing import Any
import zipfile

from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader

from app.core.binaries import resolve_ffprobe_binary
from app.models.submission import DetectionStatus
from app.processing.ingestion.archive_extractor import is_os_metadata_path
from app.processing.inspection.format_signatures import (
    ARCHIVE_FORMATS,
    detect_format_by_signature,
    format_for_extension,
    get_format_info,
    probe_magic,
)

RASTER_VALIDATED_FORMATS = frozenset({"jpeg", "png", "webp", "bmp", "tiff", "gif"})
VIDEO_AUDIO_VALIDATED_FORMATS = frozenset(
    {"mp4", "mov", "avi", "mkv", "webm", "mpeg", "wmv", "flv", "mp3", "wav", "flac", "ogg", "aac"}
)


@dataclass
class InspectedFile:
    absolute_path: Path
    relative_path: str
    filename: str
    original_extension: str
    detected_format: str
    detected_extension: str | None
    mime_type: str
    magic_description: str
    file_category: str
    detection_status: DetectionStatus
    size_bytes: int
    sha256: str
    corrupted_reason: str | None = None
    technical_metadata: dict[str, Any] = field(default_factory=dict)


def compute_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_image(file_path: Path) -> tuple[bool, dict[str, Any], str | None]:
    """Validate raster image integrity and collect dimensions, color mode, alpha, EXIF & ICC."""
    meta: dict[str, Any] = {}
    try:
        with Image.open(file_path) as img:
            img.verify()
        with Image.open(file_path) as img:
            img.load()
            exif = img.getexif()
            orientation = exif.get(274) if exif else None
            has_alpha = (
                "A" in img.getbands()
                or img.mode in ("RGBA", "LA", "PA")
                or (img.mode == "P" and "transparency" in img.info)
            )
            transposed = ImageOps.exif_transpose(img)
            meta = {
                "pillow_format": img.format,
                "width": transposed.width,
                "height": transposed.height,
                "raw_width": img.width,
                "raw_height": img.height,
                "mode": img.mode,
                "has_alpha": bool(has_alpha),
                "exif_orientation": orientation,
                "has_icc_profile": bool(img.info.get("icc_profile")),
            }
            if transposed is not img:
                transposed.close()
        return True, meta, None
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        return False, meta, f"Image validation failed: {exc}"


def _validate_pdf(file_path: Path) -> tuple[bool, dict[str, Any], str | None]:
    """Validate PDF structural readability and collect page count."""
    try:
        reader = PdfReader(str(file_path))
        page_count = len(reader.pages)
        # Touch first page text/object tree to verify readable structure
        if page_count > 0:
            _ = reader.pages[0].mediabox
        return True, {"page_count": page_count, "encrypted": bool(reader.is_encrypted)}, None
    except Exception as exc:
        return False, {}, f"PDF validation failed: {exc}"


def _validate_media_ffprobe(
    file_path: Path, timeout_seconds: int = 20
) -> tuple[bool, dict[str, Any], str | None]:
    """Validate video/audio container and streams via ffprobe."""
    ffprobe_bin = resolve_ffprobe_binary()
    if not ffprobe_bin:
        return True, {"ffprobe_available": False}, None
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
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except FileNotFoundError:
        return True, {"ffprobe_available": False}, None
    except subprocess.TimeoutExpired:
        return False, {}, "ffprobe inspection timed out"

    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or "ffprobe reported unreadable media"
        return False, {}, f"Media validation failed: {err[:300]}"

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return False, {}, "ffprobe returned invalid JSON"

    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    meta: dict[str, Any] = {
        "format_name": fmt.get("format_name"),
        "duration_seconds": float(fmt["duration"]) if fmt.get("duration") else None,
        "video_stream_count": len(video_streams),
        "audio_stream_count": len(audio_streams),
    }
    if video_streams:
        vs = video_streams[0]
        meta["width"] = vs.get("width")
        meta["height"] = vs.get("height")
        meta["video_codec"] = vs.get("codec_name")
        meta["avg_frame_rate"] = vs.get("avg_frame_rate")
    if audio_streams:
        meta["audio_codec"] = audio_streams[0].get("codec_name")

    if not streams:
        return False, meta, "Media container contains no decodable audio or video streams"
    return True, meta, None


def _validate_zip(file_path: Path) -> tuple[bool, dict[str, Any], str | None]:
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            members = zf.namelist()
            return True, {"member_count": len(members)}, None
    except Exception as exc:
        return False, {}, f"ZIP validation failed: {exc}"


class FileInspector:
    """Recursively inventories and inspects submission files using magic signatures and parsers."""

    def inspect_file(self, file_path: Path, root_dir: Path) -> InspectedFile:
        relative_path = file_path.relative_to(root_dir).as_posix()
        filename = file_path.name
        original_extension = file_path.suffix.lower()
        size_bytes = file_path.stat().st_size
        sha256 = compute_sha256(file_path)

        mime_type, magic_description = probe_magic(file_path)
        detected_format, refined_mime = detect_format_by_signature(
            file_path,
            original_extension=original_extension,
            mime_type=mime_type,
            magic_description=magic_description,
        )

        expected_format_from_ext = format_for_extension(original_extension)
        corrupted_reason: str | None = None
        technical_metadata: dict[str, Any] = {}

        # Empty file check: empty binary/known media file is corrupted
        if size_bytes == 0:
            if expected_format_from_ext and expected_format_from_ext != "txt":
                return InspectedFile(
                    absolute_path=file_path,
                    relative_path=relative_path,
                    filename=filename,
                    original_extension=original_extension,
                    detected_format="corrupted",
                    detected_extension=None,
                    mime_type="inode/x-empty",
                    magic_description=magic_description or "empty file",
                    file_category=get_format_info(expected_format_from_ext).category
                    if get_format_info(expected_format_from_ext)
                    else "unknown",
                    detection_status=DetectionStatus.CORRUPTED,
                    size_bytes=0,
                    sha256=sha256,
                    corrupted_reason=f"File '{filename}' is 0 bytes and cannot be a valid {expected_format_from_ext.upper()} file.",
                )

        # Format-specific structural validation
        if detected_format in RASTER_VALIDATED_FORMATS:
            ok, meta, err = _validate_image(file_path)
            technical_metadata.update(meta)
            if not ok:
                corrupted_reason = err
        elif detected_format == "pdf":
            ok, meta, err = _validate_pdf(file_path)
            technical_metadata.update(meta)
            if not ok:
                corrupted_reason = err
        elif detected_format in VIDEO_AUDIO_VALIDATED_FORMATS:
            ok, meta, err = _validate_media_ffprobe(file_path)
            technical_metadata.update(meta)
            if not ok:
                corrupted_reason = err
        elif detected_format == "zip":
            ok, meta, err = _validate_zip(file_path)
            technical_metadata.update(meta)
            if not ok:
                corrupted_reason = err
        elif detected_format == "unknown" and expected_format_from_ext in (
            RASTER_VALIDATED_FORMATS | {"pdf", "zip"} | VIDEO_AUDIO_VALIDATED_FORMATS
        ):
            # File claims a well-known structured format (e.g. .png, .jpg, .pdf, .mp4)
            # yet its bytes have no valid signature -> corrupted file!
            corrupted_reason = (
                f"File claims extension '{original_extension}' ({expected_format_from_ext.upper()}), "
                f"but file contents are unreadable or do not contain a valid {expected_format_from_ext.upper()} header."
            )

        if corrupted_reason:
            fallback_info = (
                get_format_info(detected_format)
                or (get_format_info(expected_format_from_ext) if expected_format_from_ext else None)
            )
            return InspectedFile(
                absolute_path=file_path,
                relative_path=relative_path,
                filename=filename,
                original_extension=original_extension,
                detected_format="corrupted",
                detected_extension=None,
                mime_type=refined_mime,
                magic_description=magic_description,
                file_category=fallback_info.category if fallback_info else "unknown",
                detection_status=DetectionStatus.CORRUPTED,
                size_bytes=size_bytes,
                sha256=sha256,
                corrupted_reason=corrupted_reason,
                technical_metadata=technical_metadata,
            )

        if detected_format in ("unknown", "empty"):
            fallback_cat = "unknown"
            if expected_format_from_ext:
                info = get_format_info(expected_format_from_ext)
                if info:
                    fallback_cat = info.category
            return InspectedFile(
                absolute_path=file_path,
                relative_path=relative_path,
                filename=filename,
                original_extension=original_extension,
                detected_format="unknown",
                detected_extension=None,
                mime_type=refined_mime,
                magic_description=magic_description,
                file_category=fallback_cat,
                detection_status=DetectionStatus.UNKNOWN_FORMAT,
                size_bytes=size_bytes,
                sha256=sha256,
                technical_metadata=technical_metadata,
            )

        fmt_info = get_format_info(detected_format)
        category = fmt_info.category if fmt_info else "unknown"
        detected_ext = fmt_info.canonical_extension if fmt_info else None

        # Classify detection status
        if detected_format in ARCHIVE_FORMATS:
            status = DetectionStatus.ARCHIVE_CONTAINER
        elif fmt_info and original_extension in fmt_info.equivalent_extensions:
            status = DetectionStatus.EXTENSION_MATCHES
        elif original_extension == "":
            status = DetectionStatus.EXTENSION_MISMATCH
        else:
            status = DetectionStatus.EXTENSION_MISMATCH

        return InspectedFile(
            absolute_path=file_path,
            relative_path=relative_path,
            filename=filename,
            original_extension=original_extension,
            detected_format=detected_format,
            detected_extension=detected_ext,
            mime_type=refined_mime,
            magic_description=magic_description,
            file_category=category,
            detection_status=status,
            size_bytes=size_bytes,
            sha256=sha256,
            technical_metadata=technical_metadata,
        )

    def inspect_directory(self, root_dir: Path) -> tuple[list[InspectedFile], list[str]]:
        """
        Recursively inspect all regular files under `root_dir`, skipping symlinks
        and recording OS metadata junk files separately.
        """
        inspected: list[InspectedFile] = []
        ignored_os_files: list[str] = []

        root_resolved = root_dir.resolve()
        all_paths = sorted(p for p in root_resolved.rglob("*") if p.is_file() and not p.is_symlink())

        for file_path in all_paths:
            rel_posix = file_path.relative_to(root_resolved).as_posix()
            if is_os_metadata_path(rel_posix):
                ignored_os_files.append(rel_posix)
                continue
            inspected.append(self.inspect_file(file_path, root_resolved))

        return inspected, ignored_os_files
