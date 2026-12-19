"""Portable resolution for optional native CLI binaries (FFmpeg, FFprobe, LibreOffice)."""

from pathlib import Path
import shutil

from app.core.config import Settings, get_settings


def _resolve_executable(configured: str | None, fallbacks: tuple[str, ...]) -> str | None:
    if configured and configured.strip():
        candidate = configured.strip()
        candidate_path = Path(candidate)
        if candidate_path.is_file():
            return str(candidate_path)
        found = shutil.which(candidate)
        if found:
            return found
    for name in fallbacks:
        found = shutil.which(name)
        if found:
            return found
    return None


def resolve_ffmpeg_binary(settings: Settings | None = None) -> str | None:
    cfg = settings or get_settings()
    return _resolve_executable(cfg.ffmpeg_binary, ("ffmpeg",))


def resolve_ffprobe_binary(settings: Settings | None = None) -> str | None:
    cfg = settings or get_settings()
    return _resolve_executable(cfg.ffprobe_binary, ("ffprobe",))


def resolve_libreoffice_binary(settings: Settings | None = None) -> str | None:
    cfg = settings or get_settings()
    return _resolve_executable(cfg.libreoffice_binary, ("soffice", "libreoffice"))
