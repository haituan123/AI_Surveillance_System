# AI Surveillance System

AI Surveillance System is the implementation for E01’s undergraduate thesis, *Design and Development of an Intelligent Video Surveillance System*, at the Posts and Telecommunications Institute of Technology (PTIT).

The app combines a Flutter interface with a Python FastAPI backend. It tracks people, matches visible faces against enrolled members, records live alerts and snapshots, analyzes uploaded videos, and answers questions using indexed surveillance evidence.

## Goal and objectives

The goal is to build an intelligent video surveillance system that helps users monitor live cameras and review recorded footage using searchable, timestamped evidence.

- Detect and track people in live and uploaded video, and recognize enrolled members when their faces are visible.
- Monitor restricted zones and record live alerts and snapshots for review.
- Analyze uploaded recordings and let users inspect detections alongside playback.
- Index surveillance evidence so users can ask questions and trace answers to the relevant frames and timestamps.

## Choose how to run it

| Setup | Use it for | Interface |
| --- | --- | --- |
| Local Windows or macOS | A webcam attached to the machine running the backend | Flutter desktop app |
| Docker Compose | Browser access and uploaded-video analysis | [localhost:8080](http://localhost:8080) |

Docker Desktop’s Linux containers may have limited access to the host webcam. Cameras are opened by the backend.

### Get the code

Clone the `main` branch:

```bash
git clone --branch main https://github.com/haituan123/AI_Surveillance_System.git
cd AI_Surveillance_System
```

To review `v09` before it is merged, run `git switch v09` after cloning. Run the setup and launch commands below from the repository root.

### Local Windows

Install 64-bit Python 3.12, Flutter with Dart 3.11.5 or a compatible newer Dart 3 release, and Visual Studio 2022 with **Desktop development with C++** and a Windows SDK. Open a PowerShell terminal in VS Code.

```powershell
.\scripts\setup.ps1
```

Setup creates or reuses `.venv`, installs Python and Flutter dependencies, creates `backend\.env` if missing, and downloads missing default AI weights. Wait for **Setup complete** before starting the app.

```powershell
.\scripts\start_windows.ps1
```

The launcher starts FastAPI at `127.0.0.1:8000` and opens the Flutter desktop app. Close the app or press **Ctrl+C** to stop the backend the launcher started. If the launcher reused an already-running backend, stop that backend in its own terminal. For routine launches, run only the start script.

For separate logs or development sessions, run `.\scripts\start_backend.ps1` and `.\scripts\start_flutter.ps1` in two terminals.

### Local macOS

Install Python 3.12, Flutter with Dart 3.11.5 or a compatible newer Dart 3 release, and Xcode with its command-line tools.

```bash
bash scripts/setup.sh
bash scripts/start_backend.sh
```

In a second terminal at the repository root, start the macOS app.

```bash
bash scripts/start_flutter.sh
```

Press **Ctrl+C** in each terminal to stop both processes. The shell backend scripts also run on Linux. For the browser UI on Linux, use Docker Compose.

### Docker Compose

Start Docker Desktop in Linux container mode, or use Docker Engine with the Compose plugin on Linux. Run:

```bash
docker compose up --build -d
docker compose ps
```

The backend downloads missing model weights into its named volume before starting. The web frontend waits for backend readiness. Watch the first startup with `docker compose logs -f backend`, then open [the web app](http://localhost:8080) when the services are healthy.

```bash
docker compose down
```

This stops the containers and keeps the database, runtime files, and models in named volumes. Local and Docker installations use separate storage. Both use backend host port `8000` by default. To run both on Windows, use `-Port 8001` with `start_windows.ps1` or set a different `BACKEND_PORT` in Docker’s root `.env`.

## Use the app

1. Open **Register** and enroll a member with clear photos containing one face each. Review the accepted and rejected images, then check the entry under **Members**.
2. Open **Surveillance**. Choose **Live webcam**, then **Add laptop webcam** if you need to register the default camera. Choose **Upload video** to analyze a recording.
3. In live mode, use **Restricted zones** to mark areas for monitoring. Open **Logs** to review live recognition events, alerts, and available snapshots.
4. Open **Video QA** to select live evidence or upload a clip into a conversation. Wait for the uploaded clip to be indexed, then ask a question and inspect its evidence snapshots and timestamps.

| Workflow | How it works | Where the results go |
| --- | --- | --- |
| Live surveillance | Tracks people, compares faces with the member gallery, and evaluates configured zones and detections | Selected recognition events, alerts, and evidence are saved in SQLite and on disk |
| Surveillance upload | Plays the source at its normal speed while the backend samples frames and produces overlays and events | Results are held in memory and disappear on backend restart. Finished jobs expire after 30 minutes by default, with cleanup triggered by later job activity |
| Video QA | Retrieves indexed observations from live sessions or conversation uploads. Gemini answers are optional, with a local rule-based fallback | Conversations, messages, uploaded-video records, and indexed evidence persist |

A live surveillance session and a temporary surveillance upload cannot run at the same time. Stop the current job before switching modes. Both upload features accept `.mp4`, `.avi`, `.mov`, `.mkv`, and `.webm`, with a default limit of 500 MiB per file. The browser must also support the video’s codec. MP4 with H.264 is a useful starting point.

## Models and existing installations

| Model | Role | Default path relative to `backend/` |
| --- | --- | --- |
| YOLOv8n with ByteTrack | Person detection and tracking | `models/yolo/yolov8n.pt` |
| InsightFace `buffalo_l` detector | Face detection and landmarks | `models/insightface/models/buffalo_l/det_10g.onnx` |
| OpenCV SFace | 128-dimensional face embeddings | `models/opencv/sface/face_recognition_sface_2021dec.onnx` |
| Custom YOLO checkpoint | Optional weapon detections | `models/runs/detect/yolov8n_weapon/weights/best.pt` |

Local setup and Docker startup download missing default weights for the first three rows. The first download needs internet access. If you configure a different YOLO checkpoint or InsightFace pack, supply its weights yourself. The custom weapon checkpoint is optional and has no automatic download. Put it at the listed path or set `WEAPON_YOLO_MODEL_PATH`. For Docker, the default path is under `/app/backend/` in the container, and the weights belong in the model volume.

You can run setup again after updating the repository. It preserves `backend/.env` and existing data. If you enrolled members under ArcFace, re-enroll them to generate SFace embeddings. If your local `backend/.env` still sets `FACE_MATCH_THRESHOLD=0.35`, it takes precedence over the new default of `0.40`.

To restore missing models without reinstalling packages on Windows:

```powershell
.\.venv\Scripts\python.exe -m backend.scripts.setup_models
```

## Configuration and storage

| Setting | Where to configure it |
| --- | --- |
| Local backend settings, model paths, and analysis thresholds | `backend/.env`, created from [backend/.env.example](backend/.env.example) |
| Docker host ports, Gemini settings, and Compose-managed sampling options | Root `.env`, optionally copied from [.env.example](.env.example) |
| Defaults inside the backend container | [docker/backend.env](docker/backend.env) |

Video QA uses **Gemini 3.6 Flash** (`gemini-3.6-flash`) by default. If the primary call fails or returns no usable answer, it tries **Gemini 3.1 Flash-Lite** (`gemini-3.1-flash-lite`). With no API key or after both model calls fail, it answers using local rules. `GEMINI_MODEL` and `GEMINI_FALLBACK_MODEL` override the default model IDs.

To enable Gemini, set `GEMINI_API_KEY` in `backend/.env` and restart the local backend. For Docker, set it in the root `.env` and run `docker compose up -d --force-recreate` to apply the new environment. Gemini requests include the question and indexed context as text. Keep actual `.env` files out of version control.

`UPLOAD_VIDEO_ANALYSIS_FPS` and `UPLOAD_VIDEO_HEAVY_FPS` control temporary surveillance sampling. The provided templates set them to 8 and 2 respectively. Playback uses the original video speed. `VIDEO_QA_ANALYSIS_FPS` and `LIVE_QA_ANALYSIS_FPS` control indexing in the QA workflows.

Local runtime files live under `backend/database/`, `backend/data/`, and `backend/models/`. Docker uses the volumes `backend_database`, `backend_data`, and `backend_models`. The Compose ports are published on all host interfaces by default, and the app has no built-in login. Run it on a trusted network.

## Verify and troubleshoot

- **Backend status** — Open [readiness](http://localhost:8000/health/readiness) or [FastAPI docs](http://localhost:8000/docs). A ready status verifies the database and storage. A real enrollment or short video analysis checks model inference.
- **Windows startup failure** — Check `backend/backend_server.err.log` and `backend/backend_server.out.log`. If model setup failed, rerun setup to reuse the downloads that finished.
- **Docker startup failure** — Run `docker compose config -q` to validate configuration, then `docker compose logs -f backend` to check startup errors and model download progress.
- **Video plays without overlays** — Check job progress. Analysis can lag behind playback, and older overlay samples can be evicted from long uploads.
- **Webcam won’t open** — Check that the source refers to the machine running the backend and close other apps using the webcam.

For development checks on Windows, install the test dependencies before running the verification script.

```powershell
.\.venv\Scripts\python.exe -m pip install -r backend/requirements-dev.txt
.\scripts\verify_project.ps1
```

The script runs backend tests, Flutter analysis, and Flutter tests in that order. It stops at the first failing stage.

To check a backend that is already running, use `python scripts/smoke_test.py` from the repository root. It makes read-only requests to the default backend URL.

## Repository layout

| Path | Contents |
| --- | --- |
| `app_flutter/` | Flutter desktop and web client |
| `backend/` | FastAPI routes, SQLite schema, AI models and pipelines, worker services, and backend tests |
| `docker/` | Backend environment defaults and the Nginx configuration |
| `scripts/` | Local setup, launch, and verification tools |
| `notebooks/` | Research, model comparison, and training notebooks |
| `docs/` | Project documents and data model diagrams |

See the [backend guide](backend/README.md) for endpoint and pipeline details.

## Team, copyright, and contact

**E01 thesis team**, Posts and Telecommunications Institute of Technology

- Trần Tuấn Hải
- Huỳnh Bá Anh Khoa
- Bùi Mạnh Khôi

**Academic supervisor** — Dr. Đỗ Đức Hào

Copyright © 2026 E01 project team, for the team’s original work. Third-party libraries and pretrained weights are distributed under their respective upstream terms.

If you use this project in a demo, course, or publication, please credit the E01 team and [send us a message on GitHub](https://github.com/haituan123/AI_Surveillance_System/issues). Please keep private footage, personal information, and credentials out of public issues.
