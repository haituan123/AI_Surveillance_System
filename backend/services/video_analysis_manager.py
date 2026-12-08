import sqlite3
import threading
import time
import logging
import os
import json
import math
from collections import deque
from contextlib import contextmanager
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import cv2

from backend.ai.analysis_engine import annotate_frame
from backend.ai.threat_detector import (
    annotate_threat_events,
)
from backend.app.config import (
    TEMP_UPLOADS_DIR,
    VIDEO_ANALYSIS_RESULT_TTL_SECONDS,
    VIDEO_ANALYSIS_STOP_TIMEOUT_SECONDS,
    UPLOAD_VIDEO_ANALYSIS_FPS,
    UPLOAD_VIDEO_HEAVY_FPS,
)
from backend.app.database import get_connection
from backend.app.models import VideoAnalysisState
from backend.app.schemas import VideoAnalysisSample
from backend.services.gallery_service import (
    AnalysisRuntime,
    build_analysis_runtime,
)
from backend.services.gemini_video_incidents import GeminiVideoReviewer
from backend.services.temporary_event_collector import TemporaryEventCollector
from backend.services.uploaded_video_analyzer import UploadedVideoAnalyzer


logger = logging.getLogger(__name__)


class VideoAnalysisError(RuntimeError):
    pass


class VideoAnalysisBusyError(VideoAnalysisError):
    pass


class VideoAnalysisNotFoundError(VideoAnalysisError):
    pass


class VideoAnalysisStopTimeoutError(VideoAnalysisError):
    pass


MAX_ANALYSIS_TIMESTAMP_SECONDS = 7 * 24 * 60 * 60
ANALYSIS_LOOKUP_TOLERANCE_SECONDS = 1.0


class _AnalysisTimeline:
    """Keep one sample per 250ms bucket, up to 1200 recent samples.

    Prefer a heavy-analysis sample over an earlier lightweight sample in a bucket.

    Serialized values are immutable. Copy references under this dedicated lock;
    decode/search outside it so readers do not delay inference publication.
    """

    def __init__(self, capacity=1200, interval_seconds=0.25):
        if capacity <= 0 or interval_seconds <= 0:
            raise ValueError("Timeline bounds must be positive")
        self._items = deque(maxlen=capacity)
        self._interval = interval_seconds
        self._lock = threading.Lock()

    def append(self, sample: VideoAnalysisSample) -> None:
        timestamp = sample.timestamp_seconds
        if not math.isfinite(timestamp) or timestamp < 0:
            return
        encoded = sample.model_dump_json()
        with self._lock:
            if self._items and (
                int(timestamp / self._interval)
                <= int(self._items[-1][0] / self._interval)
            ):
                if (timestamp >= self._items[-1][0] and
                    int(timestamp / self._interval) == int(self._items[-1][0] / self._interval)
                    and sample.heavy_analysis_performed):
                    self._items[-1] = (timestamp, encoded)
                return
            self._items.append((timestamp, encoded))

    def at_or_before(self, timestamp: float) -> dict | None:
        with self._lock:
            items = tuple(self._items)
        for actual, encoded in reversed(items):
            if actual <= timestamp:
                if timestamp - actual <= ANALYSIS_LOOKUP_TOLERANCE_SECONDS:
                    return json.loads(encoded)
                break
        return None


@dataclass
class _VideoJob:
    job_id: str
    filename: str
    input_path: Path
    state: VideoAnalysisState
    created_at: str
    processed_frames: int = 0
    total_frames: int | None = None
    progress: float | None = None
    processing_fps: float = 0.0
    completed_at: str | None = None
    error_message: str | None = None
    action_model_status: str = "not_evaluated"
    gemini_review_status: str = "not_requested"
    duration_seconds: float = 0.0
    known_events: int = 0
    unknown_events: int = 0
    threat_events: int = 0
    events_truncated: bool = False
    events: list[dict] = field(default_factory=list)
    latest_frame_jpeg: bytes | None = None
    event_snapshots: dict[str, bytes] = field(default_factory=dict)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    completed_monotonic: float | None = None
    readers: int = 0
    delete_requested: bool = False
    source_released: bool = False
    timeline: _AnalysisTimeline = field(default_factory=_AnalysisTimeline)


class VideoAnalysisManager:
    def __init__(
        self,
        *,
        connection_factory: Callable[[], sqlite3.Connection] = get_connection,
        capture_factory: Callable = cv2.VideoCapture,
        runtime_factory: Callable[
            [sqlite3.Connection], AnalysisRuntime
        ] = build_analysis_runtime,
        result_ttl_seconds: float = VIDEO_ANALYSIS_RESULT_TTL_SECONDS,
        stop_timeout_seconds: float = VIDEO_ANALYSIS_STOP_TIMEOUT_SECONDS,
        upload_root: Path = TEMP_UPLOADS_DIR,
        analysis_fps: float = UPLOAD_VIDEO_ANALYSIS_FPS,
        heavy_fps: float = UPLOAD_VIDEO_HEAVY_FPS,
        gemini_reviewer: GeminiVideoReviewer | None = None,
    ) -> None:
        self.connection_factory = connection_factory
        self.capture_factory = capture_factory
        self.runtime_factory = runtime_factory
        self.result_ttl_seconds = result_ttl_seconds
        self.stop_timeout_seconds = stop_timeout_seconds
        self.upload_root = upload_root.resolve()
        if not all(math.isfinite(rate) and rate > 0 for rate in (analysis_fps, heavy_fps)):
            raise ValueError("Upload analysis rates must be finite and positive")
        self.analysis_fps = analysis_fps
        self.heavy_fps = heavy_fps
        self.gemini_reviewer = gemini_reviewer or GeminiVideoReviewer()
        self._lock = threading.RLock()
        self._jobs: dict[str, _VideoJob] = {}

    def submit(self, input_path: Path, filename: str, *, review_with_gemini: bool = False) -> dict:
        self.cleanup_expired()
        with self._lock:
            input_path = self._safe_source_path(input_path)
            if any(job.input_path == input_path for job in self._jobs.values()):
                raise VideoAnalysisError("Source file already belongs to a job")
            if self.has_active_job():
                raise VideoAnalysisBusyError(
                    "Another uploaded video is already being analyzed"
                )
            job_id = uuid4().hex
            job = _VideoJob(
                job_id=job_id,
                filename=filename,
                input_path=input_path,
                state=VideoAnalysisState.QUEUED,
                created_at=datetime.now(timezone.utc).isoformat(),
                gemini_review_status="pending" if review_with_gemini else "not_requested",
            )
            job.thread = threading.Thread(
                target=self._run_job,
                args=(job,),
                name=f"video-analysis-{job_id}",
                daemon=True,
            )
            self._jobs[job_id] = job
            job.thread.start()
            return self._status_dict(job)

    def status(self, job_id: str) -> dict:
        self.cleanup_expired()
        with self._lock:
            return self._status_dict(self._get_job(job_id))

    def results(self, job_id: str) -> dict:
        self.cleanup_expired()
        with self._lock:
            job = self._get_job(job_id)
            return {
                "job_id": job.job_id,
                "filename": job.filename,
                "state": job.state,
                "persistent": False,
                "summary": {
                    "total_frames": job.processed_frames,
                    "duration_seconds": job.duration_seconds,
                    "average_processing_fps": job.processing_fps,
                    "known_events": job.known_events,
                    "unknown_events": job.unknown_events,
                    "threat_events": job.threat_events,
                    "events_truncated": job.events_truncated,
                },
                "events": list(job.events),
                "error_message": job.error_message,
                "action_model_status": job.action_model_status,
                "gemini_review_status": job.gemini_review_status,
            }

    def save_to_history(self, job_id: str) -> None:
        with self._lock:
            job = self._get_job(job_id)
            if job.state != VideoAnalysisState.COMPLETED:
                raise VideoAnalysisError("Wait for video analysis to finish before saving its results")
            incidents = [{
                "event_id": event["event_id"],
                "event_type": event["event_type"],
                "timestamp_seconds": event["timestamp_seconds"],
                "end_timestamp_seconds": event.get("end_timestamp_seconds", event["timestamp_seconds"]),
                "description": event.get("description"),
                "verification_status": "needs_review",
                "evidence_source": event.get("provenance"),
            } for event in job.events if event.get("is_threat")]
            values = (job.job_id, job.filename, job.created_at, job.action_model_status,
                      job.gemini_review_status, json.dumps(incidents))
        connection = self.connection_factory()
        try:
            with connection:
                connection.execute(
                    """INSERT INTO surveillance_upload_history VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(job_id) DO NOTHING""",
                    values,
                )
        finally:
            connection.close()

    def latest_frame(self, job_id: str) -> bytes | None:
        self.cleanup_expired()
        with self._lock:
            return self._get_job(job_id).latest_frame_jpeg

    def analysis(self, job_id: str, timestamp_seconds: float) -> dict:
        if not math.isfinite(timestamp_seconds) or not (
            0 <= timestamp_seconds <= MAX_ANALYSIS_TIMESTAMP_SECONDS
        ):
            raise ValueError("Timestamp must be finite and between 0 and 604800 seconds")
        self.cleanup_expired()
        with self._lock:
            timeline = self._get_job(job_id).timeline
        sample = timeline.at_or_before(timestamp_seconds)
        if sample is None:
            raise VideoAnalysisNotFoundError("No suitable analysis result is available")
        return {
            **sample, "job_id": job_id,
            "requested_timestamp_seconds": timestamp_seconds,
            "age_seconds": timestamp_seconds - sample["timestamp_seconds"],
        }

    def _safe_source_path(self, path: Path) -> Path:
        resolved = path.resolve()
        if (resolved != path.absolute() or not resolved.is_relative_to(self.upload_root)
                or not resolved.is_file()):
            raise VideoAnalysisNotFoundError("Video source is unavailable")
        return resolved

    @contextmanager
    def open_source(self, job_id: str):
        """Lease this job's source; deletion waits for the last reader."""
        self.cleanup_expired()
        with self._lock:
            job = self._get_job(job_id)
            try:
                source = self._safe_source_path(job.input_path).open("rb")
            except OSError as exc:
                raise VideoAnalysisNotFoundError("Video source is unavailable") from exc
            job.readers += 1
        try:
            yield source, job.filename, os.fstat(source.fileno()).st_size
        finally:
            source.close()
            with self._lock:
                job.readers -= 1
                if job.delete_requested and job.source_released and not job.readers:
                    self._delete_input_file(job.input_path)

    def event_snapshot(self, job_id: str, event_id: str) -> bytes | None:
        self.cleanup_expired()
        with self._lock:
            job = self._get_job(job_id)
            return job.event_snapshots.get(event_id)

    def delete(self, job_id: str) -> None:
        with self._lock:
            job = self._get_job(job_id)
            thread = job.thread
            if thread is not None and thread.is_alive():
                job.cancel_event.set()

        if thread is not None and thread.is_alive():
            thread.join(timeout=self.stop_timeout_seconds)
            if thread.is_alive():
                raise VideoAnalysisStopTimeoutError(
                    "Timed out while cancelling uploaded-video analysis"
                )

        with self._lock:
            removed = self._jobs.pop(job_id, None)
        if removed is not None:
            self._retire_source(removed)

    def has_active_job(self) -> bool:
        with self._lock:
            return any(
                job.state
                in {VideoAnalysisState.QUEUED, VideoAnalysisState.RUNNING}
                for job in self._jobs.values()
            )

    def shutdown(self) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
            for job in jobs:
                if job.thread is not None and job.thread.is_alive():
                    job.cancel_event.set()
        for job in jobs:
            if job.thread is not None and job.thread.is_alive():
                job.thread.join(timeout=self.stop_timeout_seconds)
            with self._lock:
                self._jobs.pop(job.job_id, None)
                job.delete_requested = True
                if job.thread is None or not job.thread.is_alive():
                    self._retire_source(job)

    def cleanup_expired(self) -> None:
        # All terminal states retain their source until this TTL, delete, or shutdown.
        now = time.monotonic()
        with self._lock:
            expired = [
                job_id
                for job_id, job in self._jobs.items()
                if job.completed_monotonic is not None
                and now - job.completed_monotonic >= self.result_ttl_seconds
            ]
            removed = [self._jobs.pop(job_id) for job_id in expired]
        for job in removed:
            self._retire_source(job)

    def _retire_source(self, job: _VideoJob) -> None:
        with self._lock:
            job.delete_requested = True
            if job.source_released and not job.readers:
                self._delete_input_file(job.input_path)

    def _run_job(self, job: _VideoJob) -> None:
        connection = None
        capture = None
        runtime = None
        analyzer = None
        started = time.perf_counter()
        input_fps = 0.0
        job_id = job.job_id

        with self._lock:
            job.state = VideoAnalysisState.RUNNING

        try:
            connection = self.connection_factory()
            runtime = self.runtime_factory(connection)
            collector = TemporaryEventCollector(
                member_names=runtime.member_names, max_events=500,
            )
            analyzer = UploadedVideoAnalyzer(runtime.engine, runtime.member_names,
                self.analysis_fps, self.heavy_fps)
            capture = self.capture_factory(str(job.input_path))
            if not capture.isOpened():
                raise RuntimeError("Could not open uploaded video")

            input_fps = float(capture.get(cv2.CAP_PROP_FPS) or 0.0)
            if not math.isfinite(input_fps) or input_fps <= 0:
                # Deterministic fallback for malformed/missing container FPS.
                input_fps = 25.0
            total_frames_value = int(
                capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0
            )
            with self._lock:
                job.total_frames = total_frames_value or None

            frame_index = 0
            while not job.cancel_event.is_set():
                success, frame = capture.read()
                if not success or frame is None:
                    break

                timestamp_seconds = (
                    frame_index / input_fps
                    if input_fps > 0
                    else time.perf_counter() - started
                )
                if not analyzer.due(timestamp_seconds):
                    frame_index += 1
                    with self._lock:
                        job.processed_frames = frame_index
                        job.progress = min(frame_index / job.total_frames, 1.0) if job.total_frames else None
                    continue
                if job.cancel_event.is_set():
                    break

                analysis, sample, threat_events = analyzer.analyze(frame, frame_index, timestamp_seconds)
                new_events = collector.process(analysis, threat_events)
                for event in new_events:
                    if event.get("is_threat"):
                        event["provenance"] = next((t.provenance for t in sample.threats
                            if t.threat_type == event["event_type"]), "unspecified")
                        event["verification_status"] = "needs_review"
                    else:
                        track = next((t for t in sample.tracks if t.track_id == event["track_id"]), None)
                        if track and track.attributes:
                            event["attributes"] = track.attributes.model_dump()
                annotated = annotate_frame(
                    frame,
                    analysis,
                    member_names=runtime.member_names,
                )
                annotated = annotate_threat_events(annotated, threat_events)
                encoded, buffer = cv2.imencode(".jpg", annotated)
                if not encoded:
                    raise RuntimeError(
                        "Could not encode uploaded-video analysis frame"
                    )

                frame_index += 1
                elapsed = max(time.perf_counter() - started, 1e-9)
                with self._lock:
                    encoded_bytes = buffer.tobytes()
                    for event in new_events:
                        event_id = event.get("event_id")
                        if event.get("is_threat") and event_id:
                            event["snapshot_url"] = (
                                f"/video-analysis/{job_id}/events/"
                                f"{event_id}/snapshot"
                            )
                            job.event_snapshots[event_id] = encoded_bytes
                    retained_ids = {event.get("event_id") for event in collector.events}
                    job.event_snapshots = {key: value for key, value in job.event_snapshots.items()
                                           if key in retained_ids}
                    job.processed_frames = frame_index
                    job.processing_fps = frame_index / elapsed
                    job.progress = (
                        min(frame_index / job.total_frames, 1.0)
                        if job.total_frames
                        else None
                    )
                    job.latest_frame_jpeg = encoded_bytes
                    job.action_model_status = analyzer.action_model_status
                    job.events = list(collector.events)
                    job.known_events = collector.total_known_events
                    job.unknown_events = collector.total_unknown_events
                    job.threat_events = collector.total_threat_events
                    job.events_truncated = collector.events_truncated
                sample.events = new_events
                job.timeline.append(sample)

            if frame_index == 0 and not job.cancel_event.is_set():
                raise RuntimeError(
                    "Uploaded video did not contain any readable frames"
                )
            if job.gemini_review_status == "pending" and not job.cancel_event.is_set():
                self._review_incidents(job, frame_index, input_fps)
            with self._lock:
                if job.cancel_event.is_set():
                    job.state = VideoAnalysisState.CANCELLED
                else:
                    job.state = VideoAnalysisState.COMPLETED

        except Exception as exc:
            logger.exception("Uploaded-video analysis failed")
            with self._lock:
                job.state = VideoAnalysisState.FAILED
                job.error_message = str(exc)
        finally:
            if analyzer is not None:
                analyzer.reset()
            if capture is not None:
                try:
                    capture.release()
                except Exception:
                    pass
            if runtime is not None:
                try:
                    runtime.engine.reset()
                except Exception:
                    pass
            if connection is not None:
                connection.close()

            elapsed = max(time.perf_counter() - started, 1e-9)
            with self._lock:
                job.processing_fps = job.processed_frames / elapsed
                job.duration_seconds = (
                    job.processed_frames / input_fps
                    if input_fps > 0
                    else elapsed
                )
                if job.total_frames and job.state is VideoAnalysisState.COMPLETED:
                    job.progress = 1.0
                job.completed_at = datetime.now(timezone.utc).isoformat()
                job.completed_monotonic = time.monotonic()
                job.source_released = True
                if job.delete_requested:
                    self._retire_source(job)

    def _get_job(self, job_id: str) -> _VideoJob:
        job = self._jobs.get(job_id)
        if job is None:
            raise VideoAnalysisNotFoundError("Video-analysis job not found")
        return job

    def _review_incidents(self, job: _VideoJob, frames: int, fps: float) -> None:
        with self._lock:
            job.gemini_review_status = "reviewing"
        try:
            incidents = self.gemini_reviewer.review(job.input_path, frames / fps, job.cancel_event)
        except Exception:
            logger.warning("Gemini video review failed")
            with self._lock:
                job.gemini_review_status = "failed"
            return
        with self._lock:
            if job.cancel_event.is_set():
                job.gemini_review_status = "cancelled"
                return
            for incident in incidents:
                start = incident["timestamp_seconds"]
                end = incident["end_timestamp_seconds"]
                candidates = [
                    event for event in job.events
                    if event["event_type"] == incident["event_type"]
                    and start - 1 <= event["timestamp_seconds"] <= end + 1
                ]
                shared = {
                    **incident, "is_threat": True,
                    "provenance": incident["evidence_source"],
                    "frame_index": min(frames - 1, round(start * fps)),
                }
                if candidates:
                    candidates[0].update(shared)
                else:
                    job.events.append({
                        **shared, "event_id": uuid4().hex, "track_id": None, "status": None,
                        "member_id": None, "member_name": None, "similarity": None,
                    })
                    job.threat_events += 1
            job.events.sort(key=lambda event: event["timestamp_seconds"])
            job.gemini_review_status = "completed"

    @staticmethod
    def _status_dict(job: _VideoJob) -> dict:
        return {
            "job_id": job.job_id,
            "filename": job.filename,
            "state": job.state,
            "persistent": False,
            "processed_frames": job.processed_frames,
            "total_frames": job.total_frames,
            "progress": job.progress,
            "processing_fps": job.processing_fps,
            "created_at": job.created_at,
            "completed_at": job.completed_at,
            "error_message": job.error_message,
            "action_model_status": job.action_model_status,
            "gemini_review_status": job.gemini_review_status,
        }

    def _delete_input_file(self, path: Path) -> None:
        try:
            safe_path = self._safe_source_path(path)
            safe_path.unlink()
        except (OSError, VideoAnalysisNotFoundError):
            pass


video_analysis_manager = VideoAnalysisManager()
