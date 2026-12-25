import sqlite3
import threading
import time
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

import cv2

from backend.ai.analysis_engine import annotate_frame
from backend.ai.contracts import ActiveZoneViolation, FrameAnalysis
from backend.app.config import (
    CAMERA_READ_FAILURE_LIMIT,
    LIVE_QA_ANALYSIS_FPS,
    SURVEILLANCE_STOP_TIMEOUT_SECONDS,
)
from backend.app.database import get_connection
from backend.app.models import LiveSurveillanceState
from backend.camera.webcam import open_camera_capture, resolve_camera_source
from backend.services.gallery_service import (
    AnalysisRuntime,
    build_analysis_runtime,
)
from backend.services.live_event_service import (
    LiveEventRecorder,
    camera_snapshot_dir,
)
from backend.services.frame_indexer_service import FrameIndexerService
from backend.services.zone_service import RestrictedZone, ZoneService


logger = logging.getLogger(__name__)
ZONE_REFRESH_INTERVAL_SECONDS = 0.5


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


@dataclass(frozen=True)
class LatestAnalysisSnapshot:
    analysis: FrameAnalysis
    member_names: dict[int, str]
    zone_violations: tuple[ActiveZoneViolation, ...] = ()


class LiveSurveillanceManager:
    def __init__(
        self,
        *,
        connection_factory: Callable[[], sqlite3.Connection] = get_connection,
        capture_factory: Callable = cv2.VideoCapture,
        runtime_factory: Callable[
            [sqlite3.Connection], AnalysisRuntime
        ] = build_analysis_runtime,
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
        read_failure_limit: int = CAMERA_READ_FAILURE_LIMIT,
        stop_timeout_seconds: float = SURVEILLANCE_STOP_TIMEOUT_SECONDS,
    ) -> None:
        if read_failure_limit <= 0:
            raise ValueError("Camera read failure limit must be positive")
        self.connection_factory = connection_factory
        self.capture_factory = capture_factory
        self.runtime_factory = runtime_factory
        self.event_recorder_factory = (
            event_recorder_factory or self._build_event_recorder
        )
        self.frame_indexer_factory = frame_indexer_factory or (
            lambda connection: FrameIndexerService(connection)
        )
        self.live_qa_analysis_fps = max(0.0, float(live_qa_analysis_fps))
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
        self._latest_analysis: FrameAnalysis | None = None
        self._latest_threats: list = []
        self._latest_zone_violations: tuple[ActiveZoneViolation, ...] = ()
        self._latest_frame_jpeg: bytes | None = None
        self._pending_ai_frame = None
        self._pending_ai_elapsed: float = 0.0
        self._pending_ai_frame_index: int = 0
        self._frame_condition = threading.Condition(self._lock)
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
            self._latest_analysis = None
            self._latest_threats = []
            self._latest_zone_violations = ()
            self._latest_frame_jpeg = None
            self._pending_ai_frame = None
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
                pass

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
            )

    def latest_analysis(self) -> LatestAnalysisSnapshot | None:
        with self._lock:
            if self._latest_analysis is None:
                return None
            return LatestAnalysisSnapshot(
                analysis=self._latest_analysis,
                member_names=dict(self._member_names),
                zone_violations=self._latest_zone_violations,
            )

    def latest_frame_jpeg(self) -> bytes | None:
        with self._lock:
            return self._latest_frame_jpeg

    def wait_for_next_frame(self, timeout: float = 0.5) -> bytes | None:
        with self._frame_condition:
            self._frame_condition.wait(timeout=timeout)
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
        frame_indexer = None
        restricted_zones: list[RestrictedZone] = []
        started = time.perf_counter()
        error_message = None
        final_state = LiveSurveillanceState.STOPPED

        try:
            runtime = self.runtime_factory(connection)
            camera_row = connection.execute(
                "SELECT name FROM cameras WHERE id = ?",
                (camera_id,),
            ).fetchone()
            camera_name = str(camera_row["name"]) if camera_row is not None else ""
            zone_service = ZoneService(connection)
            restricted_zones = zone_service.list_active_restricted_zones(
                camera_id
            )
            event_recorder = self.event_recorder_factory(
                connection,
                session_id,
                camera_id,
                restricted_zones,
                camera_name,
            )
            if self.live_qa_analysis_fps > 0:
                try:
                    cam_snap_dir = camera_snapshot_dir(camera_id, camera_name)
                    frame_indexer = FrameIndexerService(
                        connection,
                        snapshots_dir=cam_snap_dir,
                    )
                except Exception:
                    logger.exception(
                        "Could not initialize live Q&A indexing; surveillance will continue"
                    )
            live_source_id = f"live_session_{session_id}"
            next_qa_index_at = 0.0
            qa_index_failed = False
            capture = open_camera_capture(
                resolve_camera_source(source),
                capture_factory=self.capture_factory,
            )
            if not capture.isOpened():
                raise RuntimeError(f"Could not open camera source: {source}")
            with self._lock:
                self._capture = capture

            frame_index = 0
            consecutive_failures = 0
            ai_error: list[Exception] = []

            def _ai_worker() -> None:
                nonlocal restricted_zones, next_qa_index_at, qa_index_failed
                ai_conn = self.connection_factory()
                try:
                    ai_zone_service = ZoneService(ai_conn)
                    ai_event_recorder = self.event_recorder_factory(
                        ai_conn,
                        session_id,
                        camera_id,
                        restricted_zones,
                        camera_name,
                    )
                    ai_indexer = None
                    if self.live_qa_analysis_fps > 0:
                        try:
                            cam_snap_dir = camera_snapshot_dir(camera_id, camera_name)
                            ai_indexer = FrameIndexerService(
                                ai_conn,
                                snapshots_dir=cam_snap_dir,
                            )
                        except Exception:
                            logger.exception(
                                "Could not initialize live Q&A indexing; surveillance will continue"
                            )

                    last_processed_idx = -1
                    next_zone_refresh_at = 0.0
                    live_frame_buffer = []
                    from backend.ai.action_detector import ActionVerifier
                    from backend.ai.threat_detector import ThreatAndObjectDetector, ThreatEvent
                    from backend.ai.contracts import BoundingBox
                    from backend.app.models import ThreatType
                    import numpy as np

                    live_threat_detector = ThreatAndObjectDetector(
                        confidence_threshold=0.15,
                        weapon_confidence_threshold=0.15,
                    )
                    live_action_verifier = ActionVerifier()

                    while not stop_event.is_set():
                        with self._lock:
                            pending_frame = self._pending_ai_frame
                            pending_elapsed = self._pending_ai_elapsed
                            pending_idx = self._pending_ai_frame_index

                        if pending_frame is None or pending_idx == last_processed_idx:
                            time.sleep(0.01)
                            continue

                        last_processed_idx = pending_idx
                        analysis = runtime.engine.analyze_frame(
                            pending_frame,
                            frame_index=pending_idx,
                            timestamp_seconds=pending_elapsed,
                        )
                        # The AI worker intentionally skips capture frames.
                        # Refresh by elapsed time rather than exact frame index.
                        now = time.monotonic()
                        if now >= next_zone_refresh_at:
                            restricted_zones = ai_zone_service.list_active_restricted_zones(
                                camera_id
                            )
                            ai_event_recorder.restricted_zones = restricted_zones
                            next_zone_refresh_at = now + ZONE_REFRESH_INTERVAL_SECONDS

                        with self._lock:
                            current_threats = list(self._latest_threats)

                        annotated_ai = annotate_frame(
                            pending_frame,
                            analysis,
                            member_names=runtime.member_names,
                            restricted_zones=restricted_zones,
                            threat_events=current_threats,
                        )
                        ok_enc, buf_enc = cv2.imencode(".jpg", annotated_ai)
                        if ok_enc:
                            ai_event_recorder.process(analysis, buf_enc.tobytes())
                        with self._lock:
                            self._latest_analysis = analysis
                            self._member_names = dict(runtime.member_names)
                            self._latest_zone_violations = (
                                ai_event_recorder.active_zone_violations() if ok_enc else ()
                            )

                        if (
                            ai_indexer is not None
                            and not qa_index_failed
                            and pending_elapsed >= next_qa_index_at
                        ):
                            try:
                                live_frame_buffer.append(pending_frame)
                                if len(live_frame_buffer) > 16:
                                    live_frame_buffer.pop(0)

                                person_tracker = getattr(runtime.engine, "person_tracker", None)
                                raw_detections = []
                                if person_tracker is not None and hasattr(
                                    person_tracker,
                                    "detect_objects",
                                ):
                                    raw_detections = person_tracker.detect_objects(
                                        pending_frame,
                                        confidence=0.15,
                                    )

                                # 1. Detect threats in-memory BEFORE writing to DB
                                person_boxes = [t.bounding_box for t in analysis.tracks]
                                _, pre_threats = live_threat_detector.evaluate_detections(
                                    raw_detections,
                                    person_boxes=person_boxes,
                                    frame_bgr=pending_frame,
                                )

                                # 2. Check VideoMAE / ActionVerifier for fighting
                                if len(analysis.tracks) >= 2:
                                    for i in range(len(analysis.tracks)):
                                        for j in range(i + 1, len(analysis.tracks)):
                                            b1 = analysis.tracks[i].bounding_box
                                            b2 = analysis.tracks[j].bounding_box
                                            if (max(b1.x1, b2.x1) < min(b1.x2, b2.x2) + 150) and (
                                                max(b1.y1, b2.y1) < min(b1.y2, b2.y2) + 150
                                            ):
                                                u_box = BoundingBox(
                                                    min(b1.x1, b2.x1),
                                                    min(b1.y1, b2.y1),
                                                    max(b1.x2, b2.x2),
                                                    max(b1.y2, b2.y2),
                                                )
                                                act_res = live_action_verifier.verify_clip(
                                                    live_frame_buffer,
                                                    interaction_box=u_box,
                                                    suspected_action=ThreatType.FIGHTING,
                                                )
                                                if act_res.is_suspicious and act_res.action_type in [
                                                    ThreatType.FIGHTING,
                                                    ThreatType.VIOLENCE,
                                                    "fighting",
                                                ]:
                                                    pre_threats.append(
                                                        ThreatEvent(
                                                            threat_type=ThreatType.FIGHTING,
                                                            confidence=act_res.confidence,
                                                            description_en=act_res.description_en,
                                                            bounding_box=u_box,
                                                        )
                                                    )
                                                    break

                                # 3. Only persist to DB (objects, clothing, glasses, threats, alerts) if abnormal behavior detected
                                if pre_threats:
                                    ai_indexer.index_frame(
                                        pending_frame,
                                        camera_id=camera_id,
                                        session_or_video_id=live_source_id,
                                        timestamp_seconds=pending_elapsed,
                                        frame_number=pending_idx,
                                        analysis=analysis,
                                        raw_object_detections=raw_detections,
                                    )
                                    if ok_enc:
                                        ai_event_recorder.process_threats(
                                            pre_threats,
                                            analysis,
                                            buf_enc.tobytes(),
                                        )
                                    with self._lock:
                                        self._latest_threats = pre_threats
                                else:
                                    with self._lock:
                                        self._latest_threats = []

                                next_qa_index_at = pending_elapsed + 1.0 / self.live_qa_analysis_fps
                            except Exception:
                                qa_index_failed = True
                                logger.exception(
                                    "Live Q&A indexing failed; surveillance will continue"
                                )

                    if ai_indexer is not None:
                        try:
                            ai_indexer.flush(live_source_id)
                            ai_indexer.reset()
                        except Exception:
                            logger.exception("Live Q&A index cleanup failed")
                except Exception as exc:
                    ai_error.append(exc)
                    logger.exception("Live AI worker failed")
                finally:
                    ai_conn.close()

            ai_thread = threading.Thread(
                target=_ai_worker,
                name=f"live-ai-worker-{session_id}",
                daemon=True,
            )
            ai_thread.start()

            while not stop_event.is_set():
                if ai_error:
                    raise ai_error[0]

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
                elapsed = time.perf_counter() - started
                with self._lock:
                    self._pending_ai_frame = frame
                    self._pending_ai_elapsed = elapsed
                    self._pending_ai_frame_index = frame_index
                    cached_analysis = self._latest_analysis
                    cached_threats = list(self._latest_threats)
                    cached_names = dict(self._member_names)
                    cached_zone_violations = self._latest_zone_violations

                if cached_analysis is not None:
                    display_frame = annotate_frame(
                        frame,
                        cached_analysis,
                        member_names=cached_names,
                        restricted_zones=restricted_zones,
                        threat_events=cached_threats,
                        zone_violations=cached_zone_violations,
                    )
                else:
                    display_frame = frame

                encoded, buffer = cv2.imencode(".jpg", display_frame)
                if not encoded:
                    raise RuntimeError("Could not encode live surveillance frame")
                encoded_bytes = buffer.tobytes()

                frame_index += 1
                current_elapsed = max(time.perf_counter() - started, 1e-9)
                with self._frame_condition:
                    self._frames_processed = frame_index
                    self._fps = frame_index / current_elapsed
                    self._latest_frame_jpeg = encoded_bytes
                    self._frame_condition.notify_all()

                time.sleep(0.005)

            ai_thread.join(timeout=self.stop_timeout_seconds)

        except Exception as exc:
            final_state = LiveSurveillanceState.FAILED
            error_message = str(exc)
            logger.exception("Live surveillance worker failed")
        finally:
            if capture is not None:
                try:
                    capture.release()
                except Exception:
                    pass
                with self._lock:
                    if self._capture is capture:
                        self._capture = None
            if runtime is not None:
                try:
                    runtime.engine.reset()
                except Exception as exc:
                    if error_message is None:
                        final_state = LiveSurveillanceState.FAILED
                        error_message = f"Analysis cleanup failed: {exc}"
            if frame_indexer is not None:
                try:
                    frame_indexer.flush(f"live_session_{session_id}")
                    frame_indexer.reset()
                except Exception:
                    logger.exception("Live Q&A index cleanup failed")

            elapsed = max(time.perf_counter() - started, 1e-9)
            with self._lock:
                frames_processed = self._frames_processed
                average_fps = frames_processed / elapsed
                self._fps = average_fps
                self._state = final_state
                self._error_message = error_message
                self._latest_zone_violations = ()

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
                        datetime.now(timezone.utc).isoformat(),
                        average_fps,
                        frames_processed,
                        error_message,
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
        camera_name: str = "",
    ) -> LiveEventRecorder:
        return LiveEventRecorder(
            connection,
            session_id=session_id,
            camera_id=camera_id,
            camera_name=camera_name,
            restricted_zones=restricted_zones,
        )


surveillance_manager = LiveSurveillanceManager()
