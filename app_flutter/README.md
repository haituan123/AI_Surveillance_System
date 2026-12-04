# AI Face Security Flutter App

Flutter UI for the AI Face Recognition Security System.

## Backend integration

Run the FastAPI backend at `http://127.0.0.1:8000`, or override it when
starting Flutter:

```powershell
flutter run -d windows --dart-define=BACKEND_URL=http://127.0.0.1:8000
```

The Surveillance page supports two mutually exclusive modes:

- **Live webcam** uses a configured camera (the **Add laptop webcam** button
  creates source `0`). Live sessions save meaningful detection logs, confirmed
  unknown-person alerts, and alert snapshots through the backend.
- **Upload video** sends a local video for temporary background analysis.
  After registration, `media_kit` plays the original video from
  `/video-analysis/{job_id}/content`, with play/pause, seeking, position/duration,
  buffering, and playback-error states. Playback preserves the source aspect
  ratio with contain-fit and runs independently of AI inference.

Uploaded-video polling requests JSON status, events/results, and
`/video-analysis/{job_id}/analysis?timestamp_seconds=<player position>` roughly
every 700 ms. It never fetches `/video-analysis/{job_id}/frame` for playback.
The player is retained across polls/rebuilds, and its resources are closed on
removal/deletion. Playback completion does not cancel background analysis.

Person, object, and threat boxes are mapped from source coordinates to the
contained video rectangle, including letterboxing/pillarboxing. Labels and action
information use the returned result timestamp; future results and those more
than one second old are hidden. Missing results may indicate AI lag or evicted
timeline history, not a playback failure. AI failures do not stop source playback.

The existing upload, progress, temporary results, cancel, and clear controls remain
available. Cancel/clear deletes the temporary job and stops its analysis. Sources
otherwise remain until lazy backend TTL cleanup (30 minutes after analysis finishes
by default) or orderly shutdown. These results are not written to live history.

For Docker/web, the frontend uses the `/api` reverse proxy. The content endpoint
supports byte ranges and uses `Cache-Control: private, no-store`. Browser codec
support still applies; try MP4/H.264 when a source cannot be played.

The Dashboard and Logs pages show persistent live-mode data only. This makes it
clear that uploaded-video results are presentation-time results rather than
surveillance records.

The **Video Q&A** page maintains separate conversations, uploads and indexes
footage, and displays answers with supporting frame evidence. Answer generation
requires `GEMINI_API_KEY` in the backend environment.

See the root `README.md` for full Windows/macOS setup, backend setup, model
download, and run instructions.

On Windows, the root project provides a one-command native launcher after
running `scripts\setup.ps1` once:

```powershell
.\scripts\start_windows.ps1
```

Quick run from this directory after the backend is already running:

```bash
flutter pub get
flutter run -d windows
```

On macOS:

```bash
flutter pub get
flutter run -d macos
```

## Uploaded-video verification

```powershell
flutter analyze
flutter test
flutter test test/uploaded_video_player_test.dart
```

The focused tests cover URL generation/parsing, contain-fit geometry, player
retention, metadata-only polling, seeking timestamps, completion, failure states,
failed-delete recovery, and disposal. Widget tests use a playback double; also
check real playback on Windows and in the target browser with a supported codec.
Verify that seeking changes the analysis timestamp and that playback continues
while AI is still processing. Native playback uses the existing media-kit
dependencies; no extra Flutter package is needed.
