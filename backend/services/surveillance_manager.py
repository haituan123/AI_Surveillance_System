import logging
import os
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from math import isfinite

import cv2

from backend.ai.analysis_engine import annotate_frame
from backend.ai.contracts import FrameAnalysis
from backend.ai.dfine_detector import annotate_detections
from backend.ai.hazard_pipeline import HazardDetectionPipeline
from backend.ai.object_tracker import MultiObjectTracker
from backend.ai.threat_detector import (
    ThreatAndObjectDetector,
    ThreatEvent,
    annotate_threat_events,
)
from backend.app.config import (
    CAMERA_READ_FAILURE_LIMIT,
    DFINE_ENABLED,
    HAZARD_DETECTION_ENABLED,
    LIVE_FACE_RECOGNITION_FPS,
    LIVE_FRAME_JPEG_QUALITY,
    LIVE_OBJECT_DETECTION_FPS,
    LIVE_QA_ANALYSIS_FPS,
    LIVE_YOLO_HALF,
    LIVE_YOLO_IMAGE_SIZE,
    SURVEILLANCE_STOP_TIMEOUT_SECONDS,
)
from backend.app.database import get_connection
from backend.app.models import LiveSurveillanceState, ThreatType
from backend.camera.webcam import open_camera_capture, resolve_camera_source
from backend.services.frame_indexer_service import FrameIndexerService
from backend.services.gallery_service import (
    AnalysisRuntime,
    build_analysis_runtime,
)
from backend.services.hazard_event_service import HazardEventService
from backend.services.live_event_service import LiveEventRecorder
from backend.services.live_pipeline_profiler import (
    LivePipelineProfiler as _LivePipelineProfiler,
    build_gpu_runtime_warnings,
    collect_live_runtime_diagnostics,
)
from backend.services.zone_service import RestrictedZone, ZoneService

logger = logging.getLogger(__name__)

_FIRE_SMOKE_CLASSES = {"fire", "smoke"}

_SPECIFIC_INTERACTION_TYPES = {
    ThreatType.ROBBERY_BACKPACK,
    ThreatType.ROBBERY_PHONE,
    ThreatType.ROBBERY_MOTORBIKE,
}
_HAZARD_TYPES_OWNED_BY_HAZARD_PIPELINE = {
    ThreatType.FIRE_SMOKE,
    ThreatType.FIRE,
    ThreatType.SMOKE,
    ThreatType.EXPLOSION,
}


def _normalize_fire_smoke_event(threat: ThreatEvent) -> ThreatEvent:
    detected_label = (threat.detected_label or "").strip().lower()
    if detected_label not in _FIRE_SMOKE_CLASSES:
        detected_label = "smoke" if "smoke" in threat.description_en.lower() else "fire"
    return replace(
        threat,
        threat_type=(
            ThreatType.SMOKE if detected_label == "smoke" else ThreatType.FIRE
        ),
        detected_label=detected_label,
    )


def _map_live_object_threats(
    detector: ThreatAndObjectDetector,
    raw_detections: list[dict],
    analysis: FrameAnalysis,
    *,
    frame_bgr=None,
    include_hazard_types: bool = False,
) -> list[ThreatEvent]:
    _, mapped_threats = detector.evaluate_detections(
        raw_detections,
        person_boxes=[track.bounding_box for track in analysis.tracks],
        frame_bgr=frame_bgr,
    )
    if not include_hazard_types:
        mapped_threats = [
            threat
            for threat in mapped_threats
            if threat.threat_type not in _HAZARD_TYPES_OWNED_BY_HAZARD_PIPELINE
        ]

    specific_interactions = {
        (
            _bounding_box_key(threat),
            float(threat.confidence),
        )
        for threat in mapped_threats
        if threat.threat_type in _SPECIFIC_INTERACTION_TYPES
    }
    source_detection = next(
        (detection for detection in raw_detections if detection.get("model_name")),
        {},
    )
    persisted: list[ThreatEvent] = []
    for threat in mapped_threats:
        if threat.threat_type is ThreatType.THEFT and (
            _bounding_box_key(threat),
            float(threat.confidence),
        ) in specific_interactions:
            # The detector emits a generic THEFT and a specific ROBBERY_* event
            # for the same possible interaction. Keep the specific event so a
            # single incident does not create duplicate theft alerts.
            continue

        interaction_label = None
        if threat.threat_type in _SPECIFIC_INTERACTION_TYPES:
            interaction_label = threat.description_en.rpartition(" with ")[2] or None
        if threat.threat_type is ThreatType.FIRE_SMOKE and include_hazard_types:
            threat = _normalize_fire_smoke_event(threat)
        event_metadata = dict(threat.metadata or {})
        event_metadata["source"] = "live_object_detection"
        persisted.append(
            replace(
                threat,
                detected_label=threat.detected_label or interaction_label,
                model_name=threat.model_name or source_detection.get("model_name"),
                model_version=(
                    threat.model_version or source_detection.get("model_version")
                ),
                metadata=event_metadata,
            )
        )
    return persisted


def _normalize_class_names(value) -> list[str]:
    if isinstance(value, dict):
        values = [value[key] for key in sorted(value)]
    elif isinstance(value, (list, tuple, set)):
        values = list(value)
    else:
        return []
    normalized = []
    for item in values:
        name = str(item).strip().lower()
        if name and name not in normalized:
            normalized.append(name)
    return normalized


def _detector_class_names(detector, *, require_getter: bool = False) -> list[str]:
    getter = getattr(detector, "get_object_class_names", None)
    if callable(getter):
        return _normalize_class_names(getter())
    if require_getter:
        return []
    return _normalize_class_names(
        getattr(detector, "classes", getattr(detector, "class_names", []))
    )


def _hazard_pipeline_state(pipeline, capability: str) -> tuple[str, str | None]:
    enabled = bool(getattr(pipeline, "enabled", True))
    available = bool(getattr(pipeline, f"{capability}_available", enabled))
    error = getattr(pipeline, f"_{capability}_error", None)
    if not enabled:
        return "disabled", None
    if available:
        return "ready", None
    return "unavailable", str(error or "Detector capability is unavailable")


def _should_use_fire_smoke_fallback(
    *,
    fire_pipeline_state: str,
    object_detection_fresh: bool,
    raw_detections: list[dict],
    enable_fire_smoke_classes: bool,
) -> bool:
    return bool(
        fire_pipeline_state != "ready"
        and object_detection_fresh
        and raw_detections
        and not enable_fire_smoke_classes
    )


def _build_live_capabilities(
    object_capability: dict,
    hazard_pipeline,
    *,
    enable_flame_fallback: bool,
) -> dict[str, dict]:
    fire_pipeline_state, fire_pipeline_error = _hazard_pipeline_state(
        hazard_pipeline,
        "fire_smoke",
    )
    explosion_state, explosion_error = _hazard_pipeline_state(
        hazard_pipeline,
        "explosion",
    )
    object_classes = set(object_capability.get("supported_classes") or [])
    object_source = object_capability.get("source")
    supported_fire_smoke = sorted(object_classes & _FIRE_SMOKE_CLASSES)

    if fire_pipeline_state == "ready":
        fire_smoke = {
            "active": True,
            "state": "ready",
            "source": "hazard_pipeline",
            "supported_classes": ["fire", "smoke"],
            "degraded_fallback": False,
            "error": None,
            "pipeline_state": fire_pipeline_state,
            "pipeline_error": None,
        }
    elif supported_fire_smoke:
        is_fallback = (
            object_source == "yolo_fallback"
            or fire_pipeline_state == "unavailable"
            or set(supported_fire_smoke) != _FIRE_SMOKE_CLASSES
        )
        supported_class_error = (
            "Detector supports only "
            + ", ".join(supported_fire_smoke)
            + "; remaining fire/smoke classes are unavailable"
            if set(supported_fire_smoke) != _FIRE_SMOKE_CLASSES
            else None
        )
        fire_smoke = {
            "active": bool(object_capability.get("active")),
            "state": "degraded_fallback" if is_fallback else "ready",
            "source": object_source or "object_detector",
            "supported_classes": supported_fire_smoke,
            "degraded_fallback": is_fallback,
            "error": fire_pipeline_error or supported_class_error,
            "pipeline_state": fire_pipeline_state,
            "pipeline_error": fire_pipeline_error,
        }
    elif enable_flame_fallback:
        fire_smoke = {
            "active": True,
            "state": "degraded_fallback",
            "source": "visual_flame_fallback",
            "supported_classes": ["fire"],
            "degraded_fallback": True,
            "error": fire_pipeline_error or "Visual flame fallback does not cover smoke",
            "pipeline_state": fire_pipeline_state,
            "pipeline_error": fire_pipeline_error,
        }
    else:
        reason = fire_pipeline_error or (
            "Hazard pipeline is disabled and no active object detector supports fire/smoke"
            if fire_pipeline_state == "disabled"
            else "No active fire/smoke detector is available"
        )
        fire_smoke = {
            "active": False,
            "state": "disabled" if fire_pipeline_state == "disabled" else "unavailable",
            "source": None,
            "supported_classes": [],
            "degraded_fallback": False,
            "error": reason,
            "pipeline_state": fire_pipeline_state,
            "pipeline_error": fire_pipeline_error,
        }

    explosion = {
        "active": explosion_state == "ready",
        "state": explosion_state,
        "source": "hazard_pipeline" if explosion_state == "ready" else None,
        "supported_classes": ["explosion"] if explosion_state == "ready" else [],
        "error": explosion_error,
    }
    return {
        "object_detection": dict(object_capability),
        "fire_smoke": fire_smoke,
        "explosion": explosion,
    }


def _capability_warning(capabilities: dict[str, dict]) -> str | None:
    warnings = []
    for name, capability in capabilities.items():
        state = capability.get("state")
        if state not in {"degraded_fallback", "unavailable", "disabled"}:
            continue
        detail = capability.get("error")
        classes = capability.get("supported_classes") or []
        message = f"{name}={state}"
        if classes:
            message += f" (supported classes: {', '.join(classes)})"
        if detail:
            message += f" ({detail})"
        warnings.append(message)
    return "Live capability status: " + "; ".join(warnings) if warnings else None


def _copy_capabilities(capabilities: dict[str, dict]) -> dict[str, dict]:
    return {
        name: {
            **capability,
            "supported_classes": list(capability.get("supported_classes") or []),
        }
        for name, capability in capabilities.items()
    }


def _bounding_box_key(threat: ThreatEvent) -> tuple[int, int, int, int] | None:
    box = threat.bounding_box
    if box is None:
        return None
    return (box.x1, box.y1, box.x2, box.y2)


class SurveillanceError(RuntimeError):
    pass


class SurveillanceAlreadyRunningError(SurveillanceError):
    pass


class SurveillanceNotRunningError(SurveillanceError):
    pass


class SurveillanceStopTimeoutError(SurveillanceError):
    pass


class SurveillanceCameraNotFoundError(SurveillanceError):
    pass


class SurveillanceCameraInactiveError(SurveillanceError):
    pass


@dataclass(frozen=True)
class SurveillanceStatusSnapshot:
    state: LiveSurveillanceState
    running: bool
    camera_id: int | None
    session_id: int | None
    frames_processed: int
    fps: float
    started_at: str | None
    error_message: str | None
    capabilities: dict[str, dict] = field(default_factory=dict)


@dataclass(frozen=True)
class LatestAnalysisSnapshot:
    analysis: FrameAnalysis
    member_names: dict[int, str]


class LiveSurveillanceManager:
    def __init__(
        self,
        *,
        connection_factory: Callable[[], sqlite3.Connection] = get_connection,
        capture_factory: Callable = cv2.VideoCapture,
        runtime_factory: Callable[
            [sqlite3.Connection], AnalysisRuntime
        ] = build_analysis_runtime,
        hazard_pipeline_factory: Callable[[], HazardDetectionPipeline] = (
            HazardDetectionPipeline
        ),
        hazard_event_service_factory: Callable[..., HazardEventService] = (
            HazardEventService
        ),
        event_recorder_factory: Callable[
            [
                sqlite3.Connection,
                int,
                int,
                list[RestrictedZone] | None,
            ],
            LiveEventRecorder,
        ] | None = None,
        frame_indexer_factory: Callable[[sqlite3.Connection], FrameIndexerService]
        | None = None,
        live_qa_analysis_fps: float = LIVE_QA_ANALYSIS_FPS,
        live_object_detection_fps: float = LIVE_OBJECT_DETECTION_FPS,
        live_face_recognition_fps: float = LIVE_FACE_RECOGNITION_FPS,
        live_yolo_image_size: int = LIVE_YOLO_IMAGE_SIZE,
        live_yolo_half: bool = LIVE_YOLO_HALF,
        live_frame_jpeg_quality: int = LIVE_FRAME_JPEG_QUALITY,
        read_failure_limit: int = CAMERA_READ_FAILURE_LIMIT,
        stop_timeout_seconds: float = SURVEILLANCE_STOP_TIMEOUT_SECONDS,
    ) -> None:
        if read_failure_limit <= 0:
            raise ValueError("Camera read failure limit must be positive")
        if not isfinite(live_object_detection_fps) or live_object_detection_fps < 0:
            raise ValueError("Live object-detection FPS must be finite and non-negative")
        if not isfinite(live_face_recognition_fps) or live_face_recognition_fps < 0:
            raise ValueError("Live face-recognition FPS must be finite and non-negative")
        if live_yolo_image_size <= 0:
            raise ValueError("Live YOLO image size must be positive")
        if not 1 <= live_frame_jpeg_quality <= 100:
            raise ValueError("Live JPEG quality must be between 1 and 100")
        self.connection_factory = connection_factory
        self.capture_factory = capture_factory
        self.runtime_factory = runtime_factory
        self.hazard_pipeline_factory = hazard_pipeline_factory
        self.hazard_event_service_factory = hazard_event_service_factory
        self.event_recorder_factory = (
            event_recorder_factory or self._build_event_recorder
        )
        self.frame_indexer_factory = frame_indexer_factory or (
            lambda connection: FrameIndexerService(connection)
        )
        self.live_qa_analysis_fps = max(0.0, float(live_qa_analysis_fps))
        self.live_object_detection_fps = float(live_object_detection_fps)
        self.live_object_detection_interval = (
            0.0
            if self.live_object_detection_fps == 0
            else 1.0 / self.live_object_detection_fps
        )
        self.live_face_recognition_fps = float(live_face_recognition_fps)
        self.live_yolo_image_size = int(live_yolo_image_size)
        self.live_yolo_half = bool(live_yolo_half)
        self.live_frame_jpeg_quality = int(live_frame_jpeg_quality)
        self.read_failure_limit = read_failure_limit
        self.stop_timeout_seconds = stop_timeout_seconds

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._starting = False
        self._state = LiveSurveillanceState.IDLE
        self._camera_id: int | None = None
        self._session_id: int | None = None
        self._frames_processed = 0
        self._fps = 0.0
        self._started_at: str | None = None
        self._error_message: str | None = None
        self._capabilities: dict[str, dict] = {}
        self._latest_analysis: FrameAnalysis | None = None
        self._latest_frame_jpeg: bytes | None = None
        self._member_names: dict[int, str] = {}
        self._capture = None

    def start(self, camera_id: int) -> SurveillanceStatusSnapshot:
        with self._lock:
            if self._starting or (
                self._thread is not None and self._thread.is_alive()
            ):
                raise SurveillanceAlreadyRunningError(
                    "Live surveillance is already running"
                )
            self._starting = True

        try:
            connection = self.connection_factory()
            try:
                camera = connection.execute(
                    """
                    SELECT id, source, is_active
                    FROM cameras
                    WHERE id = ?
                    """,
                    (camera_id,),
                ).fetchone()
                if camera is None:
                    raise SurveillanceCameraNotFoundError("Camera not found")
                if not bool(camera["is_active"]):
                    raise SurveillanceCameraInactiveError("Camera is inactive")

                cursor = connection.execute(
                    """
                    INSERT INTO surveillance_sessions (camera_id, status)
                    VALUES (?, 'running')
                    """,
                    (camera_id,),
                )
                connection.commit()
                session_id = int(cursor.lastrowid)
                session = connection.execute(
                    """
                    SELECT started_at
                    FROM surveillance_sessions
                    WHERE id = ?
                    """,
                    (session_id,),
                ).fetchone()
            finally:
                connection.close()
        except Exception:
            with self._lock:
                self._starting = False
            raise

        with self._lock:
            self._stop_event = threading.Event()
            self._state = LiveSurveillanceState.RUNNING
            self._camera_id = camera_id
            self._session_id = session_id
            self._frames_processed = 0
            self._fps = 0.0
            self._started_at = str(session["started_at"])
            self._error_message = None
            self._capabilities = {}
            self._latest_analysis = None
            self._latest_frame_jpeg = None
            self._member_names = {}
            self._thread = threading.Thread(
                target=self._run_worker,
                args=(
                    str(camera["source"]),
                    camera_id,
                    session_id,
                    self._stop_event,
                ),
                name=f"live-surveillance-{session_id}",
                daemon=True,
            )
            self._starting = False
            self._thread.start()
            return self.status()

    def stop(self) -> SurveillanceStatusSnapshot:
        with self._lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                raise SurveillanceNotRunningError(
                    "Live surveillance is not running"
                )
            self._stop_event.set()
            capture = self._capture

        if capture is not None:
            try:
                capture.release()
            except Exception:
                logger.exception("Could not release live capture while stopping")

        thread.join(timeout=self.stop_timeout_seconds)
        return self.status()

    def shutdown(self) -> None:
        with self._lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                return
            self._stop_event.set()
        thread.join(timeout=self.stop_timeout_seconds)

    def status(self) -> SurveillanceStatusSnapshot:
        with self._lock:
            running = (
                self._state is LiveSurveillanceState.RUNNING
                and self._thread is not None
                and self._thread.is_alive()
                and not self._stop_event.is_set()
            )
            return SurveillanceStatusSnapshot(
                state=self._state,
                running=running,
                camera_id=self._camera_id,
                session_id=self._session_id,
                frames_processed=self._frames_processed,
                fps=self._fps,
                started_at=self._started_at,
                error_message=self._error_message,
                capabilities=_copy_capabilities(self._capabilities),
            )

    def latest_analysis(self) -> LatestAnalysisSnapshot | None:
        with self._lock:
            if self._latest_analysis is None:
                return None
            return LatestAnalysisSnapshot(
                analysis=self._latest_analysis,
                member_names=dict(self._member_names),
            )

    def latest_frame_jpeg(self) -> bytes | None:
        with self._lock:
            return self._latest_frame_jpeg

    def is_camera_running(self, camera_id: int) -> bool:
        status = self.status()
        return status.running and status.camera_id == camera_id

    def _run_worker(
        self,
        source: str,
        camera_id: int,
        session_id: int,
        stop_event: threading.Event,
    ) -> None:
        connection = self.connection_factory()
        capture = None
        runtime = None
        object_tracker = MultiObjectTracker()
        frame_indexer = None
        hazard_pipeline = None
        hazard_event_service = None
        restricted_zones: list[RestrictedZone] = []
        started = time.perf_counter()
        profiler = _LivePipelineProfiler(
            enabled=os.getenv("LIVE_PIPELINE_PROFILE", "0").strip().lower()
            in {"1", "true", "yes", "on"},
            logger=logger,
        )
        runtime_diagnostics_logged = False
        face_runtime_diagnostics_logged = False
        fallback_runtime_diagnostics_logged = False
        runtime_diagnostics_count = 0
        gpu_runtime_warnings_logged: set[str] = set()
        fps_sample_times: deque[float] = deque(maxlen=10)
        first_frame_completed_at: float | None = None
        last_frame_completed_at: float | None = None
        error_message = None
        capability_warning = None
        final_state = LiveSurveillanceState.STOPPED
        object_capability = {
            "active": False,
            "state": "unavailable",
            "source": None,
            "detector": None,
            "supported_classes": [],
            "degraded_fallback": False,
            "error": "Object detection has not been initialized",
        }
        fallback_detector = None
        fallback_classes: list[str] = []
        object_detector = None
        enable_flame_fallback = not (HAZARD_DETECTION_ENABLED or DFINE_ENABLED)
        enable_fire_smoke_classes = not HAZARD_DETECTION_ENABLED

        try:
            runtime = self.runtime_factory(connection)
            engine = getattr(runtime, "engine", None)
            configure_face_recognition = getattr(
                engine,
                "configure_face_recognition_interval",
                None,
            )
            if callable(configure_face_recognition):
                face_interval = (
                    0.0
                    if self.live_face_recognition_fps == 0
                    else 1.0 / self.live_face_recognition_fps
                )
                configure_face_recognition(face_interval)
            person_tracker = getattr(engine, "person_tracker", None)
            configure_live_inference = getattr(
                person_tracker,
                "configure_live_inference",
                None,
            )
            if callable(configure_live_inference):
                configure_live_inference(
                    image_size=self.live_yolo_image_size,
                    half=self.live_yolo_half,
                )
            object_detector = getattr(runtime, "object_detector", None)
            object_detector_error = getattr(runtime, "object_detector_error", None)

            def configure_yolo_fallback(reason: str) -> tuple[object | None, list[str], str | None]:
                candidate = getattr(
                    getattr(runtime, "engine", None),
                    "person_tracker",
                    None,
                )
                if candidate is None or not callable(
                    getattr(candidate, "detect_objects", None)
                ):
                    return None, [], "YOLO tracker fallback is not configured"
                try:
                    classes = _detector_class_names(candidate, require_getter=True)
                    if not classes:
                        raise RuntimeError(
                            "YOLO fallback did not expose its supported class list"
                        )
                except Exception as exc:
                    logger.exception("Could not inspect YOLO fallback class vocabulary")
                    return None, [], f"{type(exc).__name__}: {exc}"
                return candidate, classes, reason

            if object_detector is not None:
                object_classes = _detector_class_names(object_detector)
                object_capability = {
                    "active": False,
                    "state": "configured",
                    "source": "dfine",
                    "detector": type(object_detector).__name__,
                    "supported_classes": object_classes,
                    "degraded_fallback": False,
                    "error": None if object_classes else "D-FINE did not expose its supported classes",
                }
            else:
                unavailable_reason = (
                    str(object_detector_error)
                    if object_detector_error
                    else (
                        "D-FINE is enabled but no detector was provided"
                        if DFINE_ENABLED
                        else "D-FINE is disabled by configuration"
                    )
                )
                fallback_detector, fallback_classes, fallback_error = configure_yolo_fallback(
                    unavailable_reason
                )
                if fallback_detector is not None:
                    object_capability = {
                        "active": True,
                        "state": "degraded_fallback",
                        "source": "yolo_fallback",
                        "detector": type(fallback_detector).__name__,
                        "supported_classes": fallback_classes,
                        "degraded_fallback": True,
                        "error": unavailable_reason,
                    }
                else:
                    object_capability = {
                        "active": False,
                        "state": "unavailable",
                        "source": None,
                        "detector": None,
                        "supported_classes": [],
                        "degraded_fallback": False,
                        "error": f"{unavailable_reason}; YOLO fallback unavailable ({fallback_error})",
                    }

            threat_detector = ThreatAndObjectDetector(
                enable_flame_fallback=enable_flame_fallback,
                enable_fire_smoke_classes=enable_fire_smoke_classes,
            )
            zone_service = ZoneService(connection)
            restricted_zones = zone_service.list_active_restricted_zones(
                camera_id
            )
            event_recorder = self.event_recorder_factory(
                connection,
                session_id,
                camera_id,
                restricted_zones,
            )
            if self.live_qa_analysis_fps > 0:
                try:
                    frame_indexer = self.frame_indexer_factory(connection)
                except Exception:
                    logger.exception(
                        "Could not initialize live Q&A indexing; surveillance will continue"
                    )
            live_source_id = f"live_session_{session_id}"
            next_qa_index_at = 0.0
            qa_index_failed = False
            hazard_pipeline = self.hazard_pipeline_factory()
            capabilities = _build_live_capabilities(
                object_capability,
                hazard_pipeline,
                enable_flame_fallback=enable_flame_fallback,
            )
            capability_warning = _capability_warning(capabilities)
            with self._lock:
                self._capabilities = _copy_capabilities(capabilities)
                self._error_message = capability_warning
            hazard_event_service = self.hazard_event_service_factory(
                connection,
                session_or_video_id=f"live-session:{session_id}",
                camera_id=camera_id,
                session_id=session_id,
                heartbeat_interval_seconds=1.0,
                return_persisted_rows=False,
            )
            capture = open_camera_capture(
                resolve_camera_source(source),
                capture_factory=self.capture_factory,
            )
            if not capture.isOpened():
                raise RuntimeError(f"Could not open camera source: {source}")
            set_capture_property = getattr(capture, "set", None)
            if callable(set_capture_property):
                try:
                    set_capture_property(cv2.CAP_PROP_BUFFERSIZE, 1)
                except Exception:
                    logger.debug(
                        "Camera backend does not support a one-frame capture buffer",
                        exc_info=True,
                    )
            with self._lock:
                self._capture = capture

            frame_index = 0
            consecutive_failures = 0
            next_object_detection_at = 0.0
            latest_object_detections: list[dict] = []
            while not stop_event.is_set():
                success, frame = capture.read()
                if not success or frame is None or frame.size == 0:
                    consecutive_failures += 1
                    if consecutive_failures >= self.read_failure_limit:
                        raise RuntimeError(
                            f"Camera stopped returning frames: {source}"
                        )
                    time.sleep(0.01)
                    continue

                consecutive_failures = 0
                if stop_event.is_set():
                    break
                elapsed = time.perf_counter() - started
                analysis = runtime.engine.analyze_frame(
                    frame,
                    frame_index=frame_index,
                    timestamp_seconds=elapsed,
                )
                object_detection_due = (
                    self.live_object_detection_interval <= 0
                    or elapsed >= next_object_detection_at
                )
                object_detection_fresh = False
                if object_detection_due:
                    raw_detections = []
                    if object_detector is not None:
                        try:
                            raw_detections = object_detector.detect_objects(frame)
                            object_capability = {
                                **object_capability,
                                "active": True,
                                "state": "ready",
                                "degraded_fallback": False,
                                "error": None,
                            }
                        except Exception as exc:
                            primary_error = f"{type(exc).__name__}: {exc}"
                            object_detector = None
                            logger.exception(
                                "Live D-FINE object detector failed; trying YOLO fallback"
                            )
                            fallback_detector, fallback_classes, fallback_error = configure_yolo_fallback(
                                f"D-FINE inference failed ({primary_error})"
                            )
                            if fallback_detector is not None:
                                try:
                                    raw_detections = fallback_detector.detect_objects(
                                        frame,
                                        confidence=0.25,
                                    )
                                    object_capability = {
                                        "active": True,
                                        "state": "degraded_fallback",
                                        "source": "yolo_fallback",
                                        "detector": type(fallback_detector).__name__,
                                        "supported_classes": fallback_classes,
                                        "degraded_fallback": True,
                                        "error": f"D-FINE inference failed ({primary_error})",
                                    }
                                except Exception as fallback_exc:
                                    fallback_error = f"{type(fallback_exc).__name__}: {fallback_exc}"
                                    logger.exception("Live YOLO fallback failed")
                                    fallback_detector = None
                                    raw_detections = []
                                    object_capability = {
                                        "active": False,
                                        "state": "unavailable",
                                        "source": None,
                                        "detector": None,
                                        "supported_classes": [],
                                        "degraded_fallback": False,
                                        "error": (
                                            f"D-FINE inference failed ({primary_error}); "
                                            f"YOLO fallback failed ({fallback_error})"
                                        ),
                                    }
                            else:
                                raw_detections = []
                                object_capability = {
                                    "active": False,
                                    "state": "unavailable",
                                    "source": None,
                                    "detector": None,
                                    "supported_classes": [],
                                    "degraded_fallback": False,
                                    "error": (
                                        f"D-FINE inference failed ({primary_error}); "
                                        f"YOLO fallback unavailable ({fallback_error})"
                                    ),
                                }
                    elif fallback_detector is not None:
                        try:
                            raw_detections = fallback_detector.detect_objects(
                                frame,
                                confidence=0.25,
                            )
                            object_capability = {
                                **object_capability,
                                "active": True,
                                "state": "degraded_fallback",
                                "degraded_fallback": True,
                            }
                        except Exception as exc:
                            fallback_error = f"{type(exc).__name__}: {exc}"
                            logger.exception("Live YOLO fallback inference failed")
                            fallback_detector = None
                            raw_detections = []
                            object_capability = {
                                "active": False,
                                "state": "unavailable",
                                "source": None,
                                "detector": None,
                                "supported_classes": [],
                                "degraded_fallback": False,
                                "error": fallback_error,
                            }

                    latest_object_detections = object_tracker.update(
                        raw_detections,
                        timestamp_seconds=elapsed,
                    )
                    object_detection_fresh = True
                    if self.live_object_detection_interval > 0:
                        next_object_detection_at = (
                            time.perf_counter()
                            - started
                            + self.live_object_detection_interval
                        )
                    raw_detections = latest_object_detections
                else:
                    raw_detections = [
                        dict(detection)
                        for detection in latest_object_detections
                    ]
                hazard_events = hazard_pipeline.process_frame(
                    frame, elapsed,
                    **(
                        {
                            "raw_detections": raw_detections,
                            "raw_detections_fresh": object_detection_fresh,
                        }
                        if object_capability["active"]
                        else {}
                    ),
                )
                fire_pipeline_state, _ = _hazard_pipeline_state(
                    hazard_pipeline,
                    "fire_smoke",
                )
                if _should_use_fire_smoke_fallback(
                    fire_pipeline_state=fire_pipeline_state,
                    object_detection_fresh=object_detection_fresh,
                    raw_detections=raw_detections,
                    enable_fire_smoke_classes=enable_fire_smoke_classes,
                ):
                    fallback_fire_smoke_detector = ThreatAndObjectDetector(
                        enable_flame_fallback=False,
                        enable_fire_smoke_classes=True,
                    )
                    _, fallback_hazards = fallback_fire_smoke_detector.evaluate_detections(
                        raw_detections,
                        person_boxes=[track.bounding_box for track in analysis.tracks],
                    )
                    hazard_events.extend(
                        _normalize_fire_smoke_event(threat)
                        for threat in fallback_hazards
                        if threat.threat_type is ThreatType.FIRE_SMOKE
                    )
                object_threats = _map_live_object_threats(
                    threat_detector,
                    raw_detections,
                    analysis,
                    frame_bgr=frame,
                    include_hazard_types=fire_pipeline_state != "ready",
                )
                frame_threats = [*hazard_events, *object_threats]
                if frame_index % 15 == 0:
                    restricted_zones = zone_service.list_active_restricted_zones(
                        camera_id
                    )
                    event_recorder.restricted_zones = restricted_zones
                annotated = annotate_frame(
                    frame,
                    analysis,
                    member_names=runtime.member_names,
                    restricted_zones=restricted_zones,
                )
                annotated = annotate_threat_events(
                    annotated,
                    frame_threats,
                    copy_frame=False,
                )
                if object_capability["active"]:
                    annotated = annotate_detections(
                        annotated,
                        raw_detections,
                        copy_frame=False,
                    )
                encoded, buffer = cv2.imencode(
                    ".jpg",
                    annotated,
                    [cv2.IMWRITE_JPEG_QUALITY, self.live_frame_jpeg_quality],
                )
                if not encoded:
                    raise RuntimeError("Could not encode live surveillance frame")
                encoded_bytes = buffer.tobytes()
                hazard_event_service.process(
                    timestamp_seconds=elapsed,
                    threats=frame_threats,
                    frame_jpeg=encoded_bytes if frame_threats else None,
                )
                event_recorder.process(analysis, encoded_bytes)

                if (
                    frame_indexer is not None
                    and not qa_index_failed
                    and elapsed >= next_qa_index_at
                ):
                    try:
                        frame_indexer.index_frame(
                            frame,
                            camera_id=camera_id,
                            session_or_video_id=live_source_id,
                            timestamp_seconds=elapsed,
                            frame_number=frame_index,
                            analysis=analysis,
                            raw_object_detections=raw_detections,
                            raw_object_detections_tracked=True,
                        )
                        next_qa_index_at = (
                            time.perf_counter()
                            - started
                            + 1.0 / self.live_qa_analysis_fps
                        )
                    except Exception:
                        qa_index_failed = True
                        logger.exception(
                            "Live Q&A indexing failed; surveillance will continue"
                        )
                capabilities = _build_live_capabilities(
                    object_capability,
                    hazard_pipeline,
                    enable_flame_fallback=enable_flame_fallback,
                )
                capability_warning = _capability_warning(capabilities)
                should_collect_runtime_diagnostics = (
                    not runtime_diagnostics_logged
                    or (bool(analysis.tracks) and not face_runtime_diagnostics_logged)
                    or (
                        fallback_detector is not None
                        and not fallback_runtime_diagnostics_logged
                    )
                )
                if should_collect_runtime_diagnostics:
                    diagnostics_started_at = time.perf_counter()
                    try:
                        diagnostics = collect_live_runtime_diagnostics(
                            runtime,
                            object_detector,
                            fallback_detector,
                        )
                        for warning_message in build_gpu_runtime_warnings(diagnostics):
                            if warning_message not in gpu_runtime_warnings_logged:
                                logger.warning("%s", warning_message)
                                gpu_runtime_warnings_logged.add(warning_message)
                        if profiler.enabled:
                            profiler.set_metadata(
                                f"runtime_{runtime_diagnostics_count}",
                                diagnostics,
                            )
                        runtime_diagnostics_count += 1
                    except Exception as exc:  # noqa: BLE001 - diagnostics are fail-open
                        if profiler.enabled:
                            profiler.set_metadata(
                                f"runtime_diagnostics_error_{runtime_diagnostics_count}",
                                f"{type(exc).__name__}: {exc}",
                            )
                    finally:
                        profiler.record(
                            "runtime_diagnostics",
                            time.perf_counter() - diagnostics_started_at,
                        )
                    runtime_diagnostics_logged = True
                    if analysis.tracks:
                        face_runtime_diagnostics_logged = True
                    if fallback_detector is not None:
                        fallback_runtime_diagnostics_logged = True

                frame_index += 1
                completed_at = time.perf_counter()
                if first_frame_completed_at is None:
                    first_frame_completed_at = completed_at
                last_frame_completed_at = completed_at
                fps_sample_times.append(completed_at)
                rolling_fps = (
                    (len(fps_sample_times) - 1)
                    / max(fps_sample_times[-1] - fps_sample_times[0], 1e-9)
                    if len(fps_sample_times) >= 2
                    else 0.0
                )
                with self._lock:
                    self._frames_processed = frame_index
                    self._fps = rolling_fps
                    self._latest_analysis = analysis
                    self._latest_frame_jpeg = encoded_bytes
                    self._member_names = dict(runtime.member_names)
                    self._capabilities = _copy_capabilities(capabilities)
                    self._error_message = capability_warning

        except Exception as exc:
            final_state = LiveSurveillanceState.FAILED
            error_message = str(exc)
            logger.exception("Live surveillance worker failed")
        finally:
            if capture is not None:
                try:
                    capture.release()
                except Exception:
                    logger.exception("Could not release live capture during cleanup")
                with self._lock:
                    if self._capture is capture:
                        self._capture = None
            if runtime is not None:
                try:
                    runtime.engine.reset()
                except Exception as exc:
                    logger.exception("Live analysis engine cleanup failed")
                    if error_message is None:
                        final_state = LiveSurveillanceState.FAILED
                        error_message = f"Analysis cleanup failed: {exc}"
            object_tracker.reset()
            if frame_indexer is not None:
                try:
                    frame_indexer.flush(f"live_session_{session_id}")
                    frame_indexer.reset()
                except Exception:
                    logger.exception("Live Q&A index cleanup failed")
            if hazard_event_service is not None:
                try:
                    hazard_event_service.flush()
                except Exception as exc:
                    logger.exception("Live hazard event cleanup failed")
                    if error_message is None:
                        final_state = LiveSurveillanceState.FAILED
                        error_message = f"Hazard cleanup failed: {exc}"
            if hazard_pipeline is not None:
                hazard_pipeline.reset()
            if profiler.enabled:
                profiler.report(force=True)

            status_error_message = "; ".join(
                message
                for message in (error_message, capability_warning)
                if message
            ) or None
            with self._lock:
                frames_processed = self._frames_processed
                average_fps = (
                    (frames_processed - 1)
                    / max(last_frame_completed_at - first_frame_completed_at, 1e-9)
                    if frames_processed >= 2
                    and first_frame_completed_at is not None
                    and last_frame_completed_at is not None
                    else 0.0
                )
                self._fps = average_fps
                self._state = final_state
                self._error_message = status_error_message

            try:
                connection.execute(
                    """
                    UPDATE surveillance_sessions
                    SET status = ?,
                        ended_at = ?,
                        average_fps = ?,
                        frames_processed = ?,
                        error_message = ?
                    WHERE id = ?
                    """,
                    (
                        final_state.value,
                        datetime.now(UTC).isoformat(),
                        average_fps,
                        frames_processed,
                        status_error_message,
                        session_id,
                    ),
                )
                connection.commit()
            finally:
                connection.close()

    @staticmethod
    def _build_event_recorder(
        connection: sqlite3.Connection,
        session_id: int,
        camera_id: int,
        restricted_zones: list[RestrictedZone] | None = None,
    ) -> LiveEventRecorder:
        return LiveEventRecorder(
            connection,
            session_id=session_id,
            camera_id=camera_id,
            restricted_zones=restricted_zones,
        )


surveillance_manager = LiveSurveillanceManager()
