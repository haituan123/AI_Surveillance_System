from pathlib import Path
from uuid import uuid4
import mimetypes
import re

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from backend.app.config import (
    ALLOWED_VIDEO_EXTENSIONS,
    TEMP_UPLOADS_DIR,
    VIDEO_UPLOAD_MAX_BYTES,
)
from backend.app.schemas import (
    VideoAnalysisDeleteResponse,
    VideoAnalysisResults,
    VideoAnalysisStatus,
    VideoAnalysisAtTimestamp,
)
from backend.routes.surveillance_routes import get_surveillance_manager
from backend.services.surveillance_manager import LiveSurveillanceManager
from backend.services.video_analysis_manager import (
    VideoAnalysisBusyError,
    VideoAnalysisManager,
    VideoAnalysisNotFoundError,
    VideoAnalysisStopTimeoutError,
    MAX_ANALYSIS_TIMESTAMP_SECONDS,
    video_analysis_manager,
)

router = APIRouter(prefix="/video-analysis", tags=["video-analysis"])


def get_video_analysis_manager() -> VideoAnalysisManager:
    return video_analysis_manager


async def _save_temporary_upload(upload: UploadFile) -> Path:
    filename = upload.filename or ""
    extension = Path(filename).suffix.lower()
    if extension not in ALLOWED_VIDEO_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=(
                "Unsupported video type. Allowed extensions: "
                + ", ".join(sorted(ALLOWED_VIDEO_EXTENSIONS))
            ),
        )

    TEMP_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    target = TEMP_UPLOADS_DIR / f"{uuid4().hex}{extension}"
    total_bytes = 0
    try:
        with target.open("wb") as output:
            while chunk := await upload.read(1024 * 1024):
                total_bytes += len(chunk)
                if total_bytes > VIDEO_UPLOAD_MAX_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="Uploaded video is too large",
                    )
                output.write(chunk)
        if total_bytes == 0:
            raise HTTPException(
                status_code=400,
                detail="Uploaded video is empty",
            )
        return target
    except Exception:
        if target.exists():
            target.unlink()
        raise
    finally:
        await upload.close()


@router.post("", response_model=VideoAnalysisStatus, status_code=202)
async def submit_video_analysis(
    file: UploadFile = File(...),
    review_with_gemini: bool = Form(False),
    manager: VideoAnalysisManager = Depends(get_video_analysis_manager),
    surveillance: LiveSurveillanceManager = Depends(
        get_surveillance_manager
    ),
):
    if review_with_gemini and not manager.gemini_reviewer.api_key:
        raise HTTPException(status_code=503, detail="Gemini video review is unavailable")
    if surveillance.status().running:
        raise HTTPException(
            status_code=409,
            detail="Stop live surveillance before analyzing an uploaded video",
        )

    path = await _save_temporary_upload(file)
    try:
        if review_with_gemini:
            return manager.submit(path, file.filename or path.name, review_with_gemini=True)
        return manager.submit(path, file.filename or path.name)
    except VideoAnalysisBusyError as exc:
        if path.exists():
            path.unlink()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception:
        if path.exists():
            path.unlink()
        raise


@router.get("/{job_id}/status", response_model=VideoAnalysisStatus)
def get_video_analysis_status(
    job_id: str,
    manager: VideoAnalysisManager = Depends(get_video_analysis_manager),
):
    try:
        return manager.status(job_id)
    except VideoAnalysisNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{job_id}/save-to-history", status_code=204)
def save_video_analysis_history(
    job_id: str, manager: VideoAnalysisManager = Depends(get_video_analysis_manager),
) -> Response:
    try:
        manager.save_to_history(job_id)
    except VideoAnalysisNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except VideoAnalysisError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(status_code=204)


@router.get("/{job_id}/results", response_model=VideoAnalysisResults)
def get_video_analysis_results(
    job_id: str,
    manager: VideoAnalysisManager = Depends(get_video_analysis_manager),
):
    try:
        return manager.results(job_id)
    except VideoAnalysisNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/{job_id}/analysis", response_model=VideoAnalysisAtTimestamp)
def get_video_analysis_at_timestamp(
    job_id: str,
    timestamp_seconds: float = Query(
        ..., ge=0, le=MAX_ANALYSIS_TIMESTAMP_SECONDS, allow_inf_nan=False,
        description="Playback seconds (0–604800). Returns only a result at or before "
        "this position, at most 1 second old; never returns a future result.",
    ),
    manager: VideoAnalysisManager = Depends(get_video_analysis_manager),
):
    try:
        return manager.analysis(job_id, timestamp_seconds)
    except VideoAnalysisNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/{job_id}/frame")
def get_video_analysis_frame(
    job_id: str,
    manager: VideoAnalysisManager = Depends(get_video_analysis_manager),
):
    try:
        frame = manager.latest_frame(job_id)
    except VideoAnalysisNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if frame is None:
        raise HTTPException(
            status_code=404,
            detail="No analyzed video frame is available",
        )
    return Response(
        content=frame,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/{job_id}/content")
def get_video_analysis_content(
    job_id: str,
    request: Request,
    manager: VideoAnalysisManager = Depends(get_video_analysis_manager),
):
    lease = manager.open_source(job_id)
    try:
        source, filename, size = lease.__enter__()
    except VideoAnalysisNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    closed = False

    def close():
        nonlocal closed
        if not closed:
            closed = True
            lease.__exit__(None, None, None)

    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, no-store"}
    start, end = 0, size - 1
    range_header = request.headers.get("range")
    if range_header is not None:
        try:
            match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", range_header.strip())
            if not match or not any(match.groups()):
                raise ValueError()
            first, last = match.groups()
            if first:
                start = int(first)
                end = min(int(last), size - 1) if last else size - 1
            else:
                suffix = int(last)
                if suffix <= 0:
                    raise ValueError()
                start = max(0, size - suffix)
            if size == 0 or start >= size or start > end:
                raise ValueError()
        except ValueError:
            close()
            return Response(status_code=416, headers={
                **headers, "Content-Range": f"bytes */{size}",
            })
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    length = max(0, end - start + 1)
    headers["Content-Length"] = str(length)

    def stream():
        try:
            source.seek(start)
            remaining = length
            while remaining:
                chunk = source.read(min(128 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            close()

    return StreamingResponse(
        stream(), status_code=206 if range_header is not None else 200,
        media_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
        headers=headers, background=BackgroundTask(close),
    )


@router.get("/{job_id}/events/{event_id}/snapshot")
def get_video_analysis_event_snapshot(
    job_id: str,
    event_id: str,
    manager: VideoAnalysisManager = Depends(get_video_analysis_manager),
):
    try:
        frame = manager.event_snapshot(job_id, event_id)
    except VideoAnalysisNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if frame is None:
        raise HTTPException(status_code=404, detail="Event snapshot not found")
    return Response(
        content=frame,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@router.delete(
    "/{job_id}",
    response_model=VideoAnalysisDeleteResponse,
)
def delete_video_analysis(
    job_id: str,
    manager: VideoAnalysisManager = Depends(get_video_analysis_manager),
):
    try:
        manager.delete(job_id)
    except VideoAnalysisNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except VideoAnalysisStopTimeoutError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "message": "Temporary video-analysis job deleted",
        "job_id": job_id,
    }
