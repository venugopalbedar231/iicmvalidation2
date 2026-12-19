from pathlib import Path
import shutil
import subprocess
import tempfile

from app.core.binaries import resolve_libreoffice_binary
from app.core.config import Settings, get_settings
from app.processing.conversion.base import BaseConverter, ConversionRequest, ConversionResult
from app.processing.inspection.file_inspector import compute_sha256

SUPPORTED_DOCUMENT_SOURCES = ("docx", "doc", "odt", "rtf", "txt")


class LibreOfficeDocumentConverter(BaseConverter):
    """
    Headless LibreOffice converter for turning office/text write-ups into PDF.
    Uses an isolated temporary LibreOffice profile per invocation to prevent lock collisions.
    """

    name = "libreoffice_document_converter"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def supported_pairs(self) -> set[tuple[str, str]]:
        return {(src, "pdf") for src in SUPPORTED_DOCUMENT_SOURCES}

    def convert(self, request: ConversionRequest) -> ConversionResult:
        src = request.source_path
        dst = request.target_path
        target_fmt = request.target_format.lower()

        if target_fmt != "pdf":
            return ConversionResult(
                success=False,
                converter_name=self.name,
                source_format=request.source_format,
                target_format=target_fmt,
                error_message=f"LibreOffice converter only supports PDF target, got '{target_fmt}'.",
            )

        if src.resolve() == dst.resolve():
            return ConversionResult(
                success=False,
                converter_name=self.name,
                source_format=request.source_format,
                target_format=target_fmt,
                error_message="Refusing to overwrite original source file in-place.",
            )

        soffice_bin = resolve_libreoffice_binary(self.settings)
        if not soffice_bin:
            return ConversionResult(
                success=False,
                converter_name=self.name,
                source_format=request.source_format,
                target_format=target_fmt,
                error_message="LibreOffice headless binary (soffice) is not installed in this environment.",
            )

        dst.parent.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="tsg_lo_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            profile_dir = tmp_dir / "profile"
            out_dir = tmp_dir / "out"
            profile_dir.mkdir(parents=True, exist_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)

            cmd = [
                soffice_bin,
                "--headless",
                "--nologo",
                "--nodefault",
                "--nofirststartwizard",
                f"-env:UserInstallation=file://{profile_dir}",
                "--convert-to",
                "pdf",
                "--outdir",
                str(out_dir),
                str(src),
            ]

            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=self.settings.conversion_timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return ConversionResult(
                    success=False,
                    converter_name=self.name,
                    source_format=request.source_format,
                    target_format=target_fmt,
                    error_message=(
                        f"LibreOffice conversion timed out after {self.settings.conversion_timeout_seconds}s."
                    ),
                )

            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()[:400]
                return ConversionResult(
                    success=False,
                    converter_name=self.name,
                    source_format=request.source_format,
                    target_format=target_fmt,
                    error_message=f"LibreOffice exited with code {proc.returncode}: {err or 'conversion error'}",
                )

            expected_pdf = out_dir / f"{src.stem}.pdf"
            if not expected_pdf.exists():
                pdfs = list(out_dir.glob("*.pdf"))
                if pdfs:
                    expected_pdf = pdfs[0]

            if not expected_pdf.exists() or expected_pdf.stat().st_size == 0:
                return ConversionResult(
                    success=False,
                    converter_name=self.name,
                    source_format=request.source_format,
                    target_format=target_fmt,
                    error_message="LibreOffice finished without producing a PDF output file.",
                )

            shutil.copy2(expected_pdf, dst)

        return ConversionResult(
            success=True,
            converter_name=self.name,
            source_format=request.source_format,
            target_format="pdf",
            output_path=dst,
            output_size_bytes=dst.stat().st_size,
            output_sha256=compute_sha256(dst),
            details={"tool": "libreoffice_headless"},
        )
