from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from app.core.config import Settings
from app.processing.ai_assessment.models import DetectorInfo


@dataclass
class ImageDetectorOutcome:
    """Standardized output returned by a pluggable ML/API image AI detector."""

    detector_info: DetectorInfo
    success: bool
    score_0_100: float | None = None
    error_message: str | None = None
    raw_payload: dict[str, Any] = field(default_factory=dict)


class ImageAIDetector(ABC):
    """
    Pluggable interface for optional local-ML or external-API image AI detectors.

    All implementations MUST:
    - Declare architecture, model version, deployment mode, calibration status, and limitations.
    - Respect privacy opt-in (`ai_assessment_external_enabled`) before making any outbound call.
    - Never store or log credentials in database/report payloads.
    """

    detector_name: str = "base_detector"
    model_version: str = "1.0.0"
    architecture: str = "unspecified"
    intended_use: str = "Image synthetic-generation indicator scoring"
    supported_formats: list[str] = ["jpeg", "png", "webp"]
    deployment_mode: str = "local_ml"  # local_ml | external_api
    is_calibrated_probability: bool = False
    known_limitations: list[str] = []

    @abstractmethod
    def is_configured(self) -> tuple[bool, str]:
        """Return (configured, human_readable_status)."""

    @abstractmethod
    def predict(self, image_path: Path) -> ImageDetectorOutcome:
        """Run inference on `image_path` without modifying it."""

    def descriptor(self) -> DetectorInfo:
        configured, status_msg = self.is_configured()
        return DetectorInfo(
            detector_name=self.detector_name,
            model_version=self.model_version,
            architecture=self.architecture,
            intended_use=self.intended_use,
            supported_formats=list(self.supported_formats),
            deployment_mode=self.deployment_mode,
            is_calibrated_probability=self.is_calibrated_probability,
            configured=configured,
            interpretation=status_msg,
            known_limitations=list(self.known_limitations),
        )


class LocalMLHttpDetector(ImageAIDetector):
    """
    Optional adapter for a self-hosted local ML inference endpoint (e.g., internal
    ONNX/PyTorch service running on localhost or a private network) so private submissions
    never leave institutional infrastructure.

    Expected JSON response: `{"score": 0.0..1.0, "model_version": "...", "calibrated": false}`.
    """

    detector_name = "local_ml_http_detector"
    architecture = "Self-hosted HTTP image classifier endpoint (user-configured model)"
    intended_use = "Local institutional ML image AI-generation scoring without external data transfer"
    supported_formats = ["jpeg", "png", "webp", "bmp", "tiff"]
    deployment_mode = "local_ml"
    known_limitations = [
        "Accuracy depends on the specific locally deployed model and training distribution.",
        "Out-of-distribution artwork, heavy post-processing, and social-media recompression degrade reliability.",
        "Outputs are treated as non-definitive indicators requiring human review.",
    ]

    def __init__(self, settings: Settings) -> None:
        self._endpoint = (settings.ai_assessment_local_ml_endpoint or "").strip()
        self.detector_name = settings.ai_assessment_local_ml_model_name or self.detector_name
        self.model_version = settings.ai_assessment_local_ml_model_version or "1.0.0"
        self.is_calibrated_probability = bool(settings.ai_assessment_local_ml_calibrated)
        self._timeout = float(settings.ai_assessment_detector_timeout_seconds)

    def is_configured(self) -> tuple[bool, str]:
        if not self._endpoint:
            return False, "Local ML endpoint not configured (AI_ASSESSMENT_LOCAL_ML_ENDPOINT unset)."
        return True, f"Configured local ML endpoint ({self.detector_name} v{self.model_version})."

    def predict(self, image_path: Path) -> ImageDetectorOutcome:
        configured, msg = self.is_configured()
        info = self.descriptor()
        if not configured:
            return ImageDetectorOutcome(detector_info=info, success=False, error_message=msg)
        try:
            with image_path.open("rb") as fh:
                resp = httpx.post(
                    self._endpoint,
                    files={"file": (image_path.name, fh, "application/octet-stream")},
                    timeout=self._timeout,
                )
            resp.raise_for_status()
            payload = resp.json()
            raw_score = float(payload["score"])
            score_100 = raw_score * 100.0 if 0.0 <= raw_score <= 1.0 else max(0.0, min(100.0, raw_score))
            info.model_version = str(payload.get("model_version") or self.model_version)
            info.is_calibrated_probability = bool(
                payload.get("calibrated", self.is_calibrated_probability)
            )
            info.raw_output = {"raw_score": raw_score, "normalized_0_100": round(score_100, 2)}
            info.interpretation = (
                f"Local ML detector returned {score_100:.1f}% "
                f"({'calibrated' if info.is_calibrated_probability else 'uncalibrated indicator score'})."
            )
            return ImageDetectorOutcome(
                detector_info=info,
                success=True,
                score_0_100=round(score_100, 2),
                raw_payload=payload,
            )
        except Exception as exc:
            info.interpretation = f"Local ML detector call failed: {exc.__class__.__name__}"
            return ImageDetectorOutcome(
                detector_info=info,
                success=False,
                error_message=f"Local ML detector request failed: {exc.__class__.__name__}: {exc}",
            )


class SightengineImageDetector(ImageAIDetector):
    """
    Optional external Sightengine GenAI image detector adapter.
    Strictly disabled unless `AI_ASSESSMENT_EXTERNAL_ENABLED=true` AND credentials are provided.
    Privacy warning: transmits image bytes to api.sightengine.com.
    """

    detector_name = "sightengine_genai"
    model_version = "genai-v1"
    architecture = "External proprietary CNN/ViT ensemble (Sightengine GenAI API)"
    intended_use = "External commercial AI-generated image detection (opt-in only)"
    supported_formats = ["jpeg", "png", "webp"]
    deployment_mode = "external_api"
    is_calibrated_probability = False
    known_limitations = [
        "External API transmits submission images off-premises; requires explicit institutional opt-in.",
        "Proprietary model internals and calibration curves are not publicly verifiable.",
        "Can produce false positives on heavily edited Photoshop/3D renders or stylized digital art.",
    ]

    def __init__(self, settings: Settings) -> None:
        self._external_enabled = bool(settings.ai_assessment_external_enabled)
        self._api_user = (settings.sightengine_api_user or "").strip()
        self._api_secret = (settings.sightengine_api_secret or "").strip()
        self._timeout = float(settings.ai_assessment_detector_timeout_seconds)

    def is_configured(self) -> tuple[bool, str]:
        if not self._external_enabled:
            return (
                False,
                "External detectors are disabled (AI_ASSESSMENT_EXTERNAL_ENABLED=false); "
                "private submission files are kept strictly local.",
            )
        if not self._api_user or not self._api_secret:
            return False, "Sightengine credentials (SIGHTENGINE_API_USER/SECRET) are not configured."
        return True, "Sightengine GenAI external API is enabled and configured."

    def predict(self, image_path: Path) -> ImageDetectorOutcome:
        configured, msg = self.is_configured()
        info = self.descriptor()
        if not configured:
            return ImageDetectorOutcome(detector_info=info, success=False, error_message=msg)
        try:
            with image_path.open("rb") as fh:
                resp = httpx.post(
                    "https://api.sightengine.com/1.0/check.json",
                    data={
                        "models": "genai",
                        "api_user": self._api_user,
                        "api_secret": self._api_secret,
                    },
                    files={"media": (image_path.name, fh, "application/octet-stream")},
                    timeout=self._timeout,
                )
            resp.raise_for_status()
            payload = resp.json()
            raw_val = float(payload.get("type", {}).get("ai_generated", 0.0))
            score_100 = round(max(0.0, min(100.0, raw_val * 100.0)), 2)
            info.raw_output = {"ai_generated": raw_val, "normalized_0_100": score_100}
            info.interpretation = (
                f"Sightengine GenAI returned uncalibrated indicator score {score_100:.1f}%."
            )
            return ImageDetectorOutcome(
                detector_info=info,
                success=True,
                score_0_100=score_100,
                raw_payload={"type": payload.get("type")},
            )
        except Exception as exc:
            info.interpretation = f"Sightengine API call failed: {exc.__class__.__name__}"
            return ImageDetectorOutcome(
                detector_info=info,
                success=False,
                error_message=f"Sightengine API error: {exc.__class__.__name__}: {exc}",
            )


class HiveImageDetector(ImageAIDetector):
    """
    Optional external Hive Moderation AI-generated media detector adapter.
    Strictly disabled unless `AI_ASSESSMENT_EXTERNAL_ENABLED=true` AND `HIVE_API_KEY` is set.
    """

    detector_name = "hive_ai_generated"
    model_version = "v2-sync"
    architecture = "External proprietary multimodal AI-generation classifier (Hive Moderation API)"
    intended_use = "External commercial AI-generated image detection (opt-in only)"
    supported_formats = ["jpeg", "png", "webp"]
    deployment_mode = "external_api"
    is_calibrated_probability = False
    known_limitations = [
        "External API transmits submission images off-premises; requires explicit opt-in.",
        "Score is an uncalibrated model confidence and not statistical proof of AI generation.",
        "Digital illustration, heavy Photoshop retouching, and CGI renders may elevate scores.",
    ]

    def __init__(self, settings: Settings) -> None:
        self._external_enabled = bool(settings.ai_assessment_external_enabled)
        self._api_key = (settings.hive_api_key or "").strip()
        self._timeout = float(settings.ai_assessment_detector_timeout_seconds)

    def is_configured(self) -> tuple[bool, str]:
        if not self._external_enabled:
            return (
                False,
                "External detectors are disabled (AI_ASSESSMENT_EXTERNAL_ENABLED=false); "
                "private submission files are kept strictly local.",
            )
        if not self._api_key:
            return False, "Hive API key (HIVE_API_KEY) is not configured."
        return True, "Hive AI-Generated external API is enabled and configured."

    def predict(self, image_path: Path) -> ImageDetectorOutcome:
        configured, msg = self.is_configured()
        info = self.descriptor()
        if not configured:
            return ImageDetectorOutcome(detector_info=info, success=False, error_message=msg)
        try:
            with image_path.open("rb") as fh:
                resp = httpx.post(
                    "https://api.thehive.ai/api/v2/task/sync",
                    headers={"Authorization": f"Token {self._api_key}"},
                    files={"media": (image_path.name, fh, "application/octet-stream")},
                    timeout=self._timeout,
                )
            resp.raise_for_status()
            payload = resp.json()
            classes = (
                payload.get("status", [{}])[0]
                .get("response", {})
                .get("output", [{}])[0]
                .get("classes", [])
            )
            ai_cls = next((c for c in classes if c.get("class") == "ai_generated"), None)
            raw_val = float(ai_cls["score"]) if ai_cls and "score" in ai_cls else 0.0
            score_100 = round(max(0.0, min(100.0, raw_val * 100.0)), 2)
            info.raw_output = {"ai_generated": raw_val, "normalized_0_100": score_100}
            info.interpretation = (
                f"Hive AI detector returned uncalibrated indicator score {score_100:.1f}%."
            )
            return ImageDetectorOutcome(
                detector_info=info,
                success=True,
                score_0_100=score_100,
                raw_payload={"ai_generated": raw_val},
            )
        except Exception as exc:
            info.interpretation = f"Hive API call failed: {exc.__class__.__name__}"
            return ImageDetectorOutcome(
                detector_info=info,
                success=False,
                error_message=f"Hive API error: {exc.__class__.__name__}: {exc}",
            )


def build_configured_image_detectors(settings: Settings) -> list[ImageAIDetector]:
    """
    Instantiate configured optional ML/API image detectors based on Settings.
    External APIs are NEVER activated unless `ai_assessment_external_enabled` is True.
    """
    provider = (settings.ai_assessment_external_provider or "none").strip().lower()
    detectors: list[ImageAIDetector] = []
    if provider == "local_ml":
        detectors.append(LocalMLHttpDetector(settings))
    elif provider == "sightengine":
        detectors.append(SightengineImageDetector(settings))
    elif provider == "hive":
        detectors.append(HiveImageDetector(settings))
    return detectors
