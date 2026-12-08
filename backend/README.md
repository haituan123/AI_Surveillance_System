# Face Security Backend

FastAPI backend for member registration, live webcam surveillance, persistent
live logs/alerts, and temporary uploaded-video analysis.

## Recommended Docker Run

From the repository root:

```powershell
docker compose up --build
```

This starts the FastAPI backend on `http://localhost:8000` and the Flutter web
client on `http://localhost:8080`. Runtime database, data, and model files are
stored in Docker volumes so a fresh clone does not need manual directory setup.
Both published ports bind to loopback. A shared-network deployment requires an
authenticated gateway in front of the app.

## Install

Run commands from the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r backend/requirements.txt
```

macOS/Linux shell equivalent:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r backend/requirements.txt
```

For development and API tests:

```powershell
python -m pip install -r backend/requirements-dev.txt
```

## Configure

Configuration uses environment variables. See `backend/.env.example` for all
supported names and defaults. Relative configured paths are resolved from the
`backend/` directory.

The backend creates its required runtime directories during application
startup. By default:

```text
backend/database/app.db
backend/data/known_faces/
backend/data/embeddings/
backend/data/snapshots/
backend/data/test_videos/
backend/data/temp_uploads/
```

### Surveillance upload action recognition

Set `UPLOAD_VIDEO_ACTION_MODEL` to a local VideoMAE classification checkpoint
to enable action classification for Surveillance uploads. The checkpoint must include labels for
the actions you want reported, such as `firearm discharge`,
`backpack snatching`, `motorcycle robbery`, or `carjacking`.
Without an action model, uploads still report object detections and possible
snatches backed by changes in object association between tracked people.
The API continues to return Surveillance uploads as temporary analysis jobs.
The upload status reports whether action recognition ran for the job.

In the Surveillance upload screen, **Review with Gemini** optionally sends the
selected video and its audio to Google's Files API using the configured
`GEMINI_API_KEY` and `GEMINI_MODEL`. The option resets after each submission.
The backend requests deletion of the uploaded provider copy after the review.
Review results are incident candidates. Select one to seek to its clip offset.

After analysis completes, **Save to Q&A history** stores incident notes with the
source filename, upload time, clip offsets, and review status. The video file
and frames retain the temporary upload lifecycle. In Video Q&A, select
**Uploaded videos**, then **Saved review notes**.

## Run

Use the single application entry point:

```powershell
python -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000
```

Health check:

```text
GET http://127.0.0.1:8000/health
```

Expected response:

```json
{"status":"ok"}
```

## Current API

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Backend health check |
| GET | `/health/readiness` | Check database schema, runtime storage, AI asset state, and active workers |
| POST | `/members/register` | Register a member using multipart `name` and `images` fields |
| GET | `/members` | List registered members |
| GET | `/members/{id}` | Get a member and saved face images |
| DELETE | `/members/{id}` | Delete a member and associated local files |
| POST | `/cameras` | Create a camera configuration |
| GET | `/cameras` | List active cameras |
| GET | `/cameras/{id}` | Get one camera configuration |
| PATCH | `/cameras/{id}` | Update or reactivate a camera |
| DELETE | `/cameras/{id}` | Soft-deactivate a camera |
| POST | `/cameras/{id}/test` | Test the source and return frame dimensions |
| GET | `/cameras/{id}/snapshot` | Return a non-persistent JPEG preview |
| POST | `/surveillance/start` | Start the live worker for one active camera |
| POST | `/surveillance/stop` | Stop the current live worker |
| GET | `/surveillance/status` | Get live state, FPS, and processed-frame count |
| GET | `/surveillance/latest` | Get the latest typed recognition results |
| GET | `/surveillance/frame` | Get the latest annotated JPEG frame |
| GET | `/logs` | List persistent live detection logs |
| GET | `/logs/latest` | Get the latest persistent live log |
| GET | `/alerts` | List persistent live alerts |
| GET | `/alerts/latest` | Get the latest persistent live alert |
| GET | `/alerts/{id}` | Get one alert |
| PATCH | `/alerts/{id}/read` | Mark an alert read or unread |
| GET | `/alerts/{id}/snapshot` | Return the saved alert JPEG |
| POST | `/video-analysis` | Submit a temporary uploaded-video job |
| GET | `/video-analysis/{job_id}/content` | Stream the original registered source with HTTP byte ranges |
| GET | `/video-analysis/{job_id}/analysis?timestamp_seconds=12.5` | Get suitable timestamped AI metadata for playback |
| GET | `/video-analysis/{job_id}/status` | Get progress and processing state |
| GET | `/video-analysis/{job_id}/results` | Get temporary partial/final events |
| GET | `/video-analysis/{job_id}/frame` | Get the latest annotated temporary frame |
| GET | `/video-analysis/{job_id}/events/{event_id}/snapshot` | Get a retained temporary event snapshot |
| DELETE | `/video-analysis/{job_id}` | Cancel/delete a temporary job |

The member routes intentionally preserve the contract used by the Flutter
application. They must not be renamed to `/enroll/`.

Camera deletion is intentionally a soft deactivation. This hides the camera
from the default active list while preserving references from historical live
sessions. Use `GET /cameras?include_inactive=true` to include deactivated
cameras, and `PATCH /cameras/{id}` with `{"is_active": true}` to reactivate one.

Camera testing and snapshots open the configured source only long enough to
read a frame and always release it afterward. Snapshot previews are returned
directly as JPEG bytes and are not stored in SQLite or the snapshot directory.
Preview and test endpoints reject a camera while it is owned by live
surveillance.

## Live-surveillance lifecycle

Only one live camera worker runs at a time. Starting surveillance creates a
`surveillance_sessions` record, loads the current member gallery, opens the
configured camera, and processes frames with the shared AI engine. Stopping the
worker releases the camera and records its final status, frame count, FPS, and
end time.

The latest annotated frame and analysis result are held in memory for Flutter
polling.

## Persistent live events

Live surveillance writes meaningful state events rather than one database row
for every processed frame:

- A known member is logged when that track first becomes known or changes
  identity.
- A possible unknown person must remain unknown for the configured number of
  frames before it is logged and creates an alert.
- Repeated alerts for the same unknown track are limited by a configurable
  cooldown.
- Unknown restricted-zone lingering alerts are created after the configured
  dwell time, 5 seconds by default.
- Low-quality/no-face frames do not create false unknown logs.
- Confirmed unknown alerts save the annotated frame under
  `backend/data/snapshots/`.

These rules apply only to the live worker. Uploaded-video processing calls the
shared AI engine directly and does not create database logs, alerts, sessions,
or persistent snapshots.

## Temporary uploaded-video analysis

Uploaded videos are copied to `backend/data/temp_uploads/` and registered to a
background job. Flutter plays the original source through `media_kit`, independently
of decoding/inference. Every approximately 700 ms it polls JSON status, temporary
results, and analysis for the current player position. `/frame` remains available
for compatibility; it is not the uploaded-video playback transport.

`GET /video-analysis/{job_id}/content` accepts only a registered job ID, never a
filesystem path. Serving and deletion enforce upload-root containment and reject
redirected paths. Full requests return `200`; valid single byte ranges (closed,
open-ended, or suffix) return `206` with `Accept-Ranges`, `Content-Range`,
`Content-Length`, and the source media type. Invalid/unsatisfiable ranges return
`416`; unavailable jobs/files return `404`. Content responses use
`Cache-Control: private, no-store`. Multiple ranges are not supported.

`GET /video-analysis/{job_id}/analysis?timestamp_seconds=12.5` returns the nearest
retained result at or before the requested position, no more than one second old.
It never returns a future result. The response includes `job_id`,
`requested_timestamp_seconds`, actual `timestamp_seconds`, `age_seconds`,
`frame_index`, source `width`/`height`, tracks/recognition, objects, threats,
attributes, actions, and timestamped events. A valid request with no suitable
result returns `404`. Missing, negative, non-finite, or greater-than-604800-second
timestamps return `422`.

Upload-only coordination reuses the shared identity engine, attribute extractor,
threat rules, action verifier, and temporary event collector. The default sampling
rates are configured independently from playback:

```dotenv
UPLOAD_VIDEO_ANALYSIS_FPS=8
UPLOAD_VIDEO_HEAVY_FPS=2
```

Both rates must be finite and positive; heavy FPS is capped at identity-analysis
FPS. Decoding proceeds sequentially without a frame queue or playback pacing.
Frames are sampled deterministically using source frame index and declared FPS
(25 FPS fallback for invalid metadata); variable-frame-rate sources can drift.
The person-only tracker does not expose reusable all-class results, so a separate
lower-rate YOLO object pass remains necessary without changing the live tracker.

The action buffer retains at most 16 frames resized to 320x180. Each job's
thread-safe timeline retains at most 1,200 samples, coalesced into 250 ms buckets
with preference for heavy-analysis samples. Reads copy immutable references under
a dedicated short-held lock and search/decode outside it. Temporary events are
capped at 500 and obsolete event snapshots are pruned. This fixed upload cap is
not controlled by the legacy `VIDEO_ANALYSIS_MAX_EVENTS` collector setting.

Object classes depend on the configured weights. Default COCO YOLO supports
common bags, phones, bicycles, motorcycles, and knives, but not dedicated
gun/fire/smoke classes. Visual flame and object-interaction rules are heuristic.
ActionVerifier normally uses motion heuristics; VideoMAE requires suitable local
weights or explicit `LOAD_REMOTE_HF_MODELS=1` opt-in for remote loading. Metadata
includes provenance where available; rule-derived labels are not proof of an
incident.

Source files remain available after completed, failed, and cancelled analysis
while the job exists. Explicit `DELETE`, TTL cleanup, and orderly manager shutdown
remove job-owned source files. Active readers hold leases, deferring unlink until
the final reader closes and the analysis worker has released the source.
Cancellation is cooperative; a slow native inference call can cause DELETE to
return `503` on stop timeout, leaving the job available for a later retry.

Temporary results are explicitly marked `"persistent": false`. Source/result TTL
defaults to 30 minutes after the worker finishes. Expiry cleanup is lazy on manager
activity, not periodic. Jobs and results are in memory; abrupt process termination
can leave source files without registered jobs. This phase has no crash-recovery
sweeper. Only orderly shutdown performs manager cleanup.

Live surveillance and uploaded-video analysis are mutually exclusive so the
demo does not run two heavy model pipelines concurrently. Uploaded-video
analysis never inserts rows into `surveillance_sessions`, `detection_logs`, or
`alerts`.

## Database persistence boundary

SQLite schema version 2 contains:

| Table | Purpose |
|---|---|
| `people` | Registered members |
| `face_embeddings` | Registered face-image and embedding references |
| `cameras` | Webcam or future stream-source configuration |
| `surveillance_sessions` | Persistent live-camera sessions only |
| `detection_logs` | Persistent events produced by live surveillance |
| `alerts` | Persistent live alerts and snapshot references |
| `zones` | Camera-specific restricted-area polygons |

Uploaded-video analysis is intentionally non-persistent. It has no job, video,
session, detection, or alert table. Uploaded files and analysis results stay
in temporary storage only.

## Shared AI engine

`backend/ai/analysis_engine.py` provides the shared, non-persistent frame
pipeline used by both processing modes. It combines YOLOv8 + ByteTrack
person tracks with InsightFace gallery matching and an independent recognition
buffer for each track.

The engine returns typed frame results and optionally draws an annotated frame.
It does not access SQLite, save snapshots, or decide whether results are
persistent. Those responsibilities belong to the live and uploaded-video
orchestrators.

## Test

Backend API and member-service tests do not load or download InsightFace:

```powershell
python -m unittest discover -s backend/tests -v
```

Activate the project `.venv` first (or use `.\.venv\Scripts\python.exe` on Windows
from the repository root). Real inference requires the dependencies installed in
that environment, even when tests using fake models pass under a global Python.

Focused uploaded-video tests:

```powershell
.\.venv\Scripts\python.exe -m unittest backend.tests.test_video_analysis_api backend.tests.test_video_analysis_manager backend.tests.test_uploaded_video_analyzer -v
```

Additional checks:

```powershell
python -m compileall backend
cd app_flutter
flutter analyze
```

## AI model loading

Read-only member requests and health checks do not initialize face-detection or
embedding models. Registration initializes the required AI components lazily
only after basic request validation succeeds.

InsightFace `buffalo_l` is downloaded by InsightFace the first time a real
embedding extraction requires it. Unit tests use test doubles and do not
download this model.
