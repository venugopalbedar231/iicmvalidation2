from pathlib import Path
import shutil
import subprocess

from app.core.binaries import resolve_ffmpeg_binary
from app.core.config import Settings, get_settings
from app.processing.conversion.base import BaseConverter, ConversionRequest, ConversionResult
from app.processing.inspection.file_inspector import compute_sha256

SUPPORTED_VIDEO_SOURCES = ("mov", "avi", "mkv", "webm", "mpeg", "wmv", "flv")
SUPPORTED_AUDIO_SOURCES = ("wav", "flac", "ogg", "aac", "mp3")


class FFmpegVideoConverter(BaseConverter):
    """
    FFmpeg-backed converter exclusively for video and audio streams.
    Preserves resolution, aspect ratio, frame rate, audio tracks, and duration.
    """

    name = "ffmpeg_media_converter"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def supported_pairs(self) -> set[tuple[str, str]]:
        pairs: set[tuple[str, str]] = set()
        for src in SUPPORTED_VIDEO_SOURCES:
            pairs.add((src, "mp4"))
        for src in SUPPORTED_AUDIO_SOURCES:
            for dst in ("mp3", "wav"):
                if src != dst:
                    pairs.add((src, dst))
        return pairs

    def convert(self, request: ConversionRequest) -> ConversionResult:
        src = request.source_path
        dst = request.target_path
        target_fmt = request.target_format.lower()

        if src.resolve() == dst.resolve():
            return ConversionResult(
                success=False,
                converter_name=self.name,
                source_format=request.source_format,
                target_format=target_fmt,
                error_message="Refusing to overwrite original source file in-place.",
            )

        ffmpeg_bin = resolve_ffmpeg_binary(self.settings)
        if not ffmpeg_bin:
            return ConversionResult(
                success=False,
                converter_name=self.name,
                source_format=request.source_format,
                target_format=target_fmt,
                error_message="FFmpeg binary is not installed in this runtime environment.",
            )

        dst.parent.mkdir(parents=True, exist_ok=True)

        if target_fmt == "mp4":
            # Ensure dimensions are even for yuv420p compatibility only if odd, otherwise preserve exact resolution
            vf_filter = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
            cmd = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-vf",
                vf_filter,
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(dst),
            ]
        elif target_fmt == "mp3":
            cmd = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-vn",
                "-c:a",
                "libmp3lame",
                "-q:a",
                "2",
                str(dst),
            ]
        elif target_fmt == "wav":
            cmd = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-vn",
                "-c:a",
                "pcm_s16le",
                str(dst),
            ]
        else:
            return ConversionResult(
                success=False,
                converter_name=self.name,
                source_format=request.source_format,
                target_format=target_fmt,
                error_message=f"Unsupported FFmpeg target format '{target_fmt}'.",
            )

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.settings.conversion_timeout_seconds,
                check=False,
            )
        except FileNotFoundError:
            return ConversionResult(
                success=False,
                converter_name=self.name,
                source_format=request.source_format,
                target_format=target_fmt,
                error_message="FFmpeg binary is not installed in this runtime environment.",
            )
        except subprocess.TimeoutExpired:
            failed_copy = self._preserve_failed(dst, request.failed_artifacts_dir)
            return ConversionResult(
                success=False,
                converter_name=self.name,
                source_format=request.source_format,
                target_format=target_fmt,
                error_message=(
                    f"FFmpeg conversion timed out after {self.settings.conversion_timeout_seconds}s."
                ),
                failed_artifact_path=failed_copy,
            )

        if proc.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
            failed_copy = self._preserve_failed(dst, request.failed_artifacts_dir)
            stderr_msg = (proc.stderr or "").strip()[:400]
            return ConversionResult(
                success=False,
                converter_name=self.name,
                source_format=request.source_format,
                target_format=target_fmt,
                error_message=f"FFmpeg exited with code {proc.returncode}: {stderr_msg or 'conversion error'}",
                failed_artifact_path=failed_copy,
            )

        return ConversionResult(
            success=True,
            converter_name=self.name,
            source_format=request.source_format,
            target_format=target_fmt,
            output_path=dst,
            output_size_bytes=dst.stat().st_size,
            output_sha256=compute_sha256(dst),
            details={"tool": "ffmpeg", "codec_profile": "h264_yuv420p_crf18" if target_fmt == "mp4" else target_fmt},
        )

    @staticmethod
    def _preserve_failed(dst: Path, failed_dir: Path | None) -> Path | None:
        if not dst.exists():
            return None
        if failed_dir:
            failed_dir.mkdir(parents=True, exist_ok=True)
            moved = failed_dir / dst.name
            shutil.move(str(dst), str(moved))
            return moved
        dst.unlink(missing_ok=True)
        return None
