# D-FINE-S / Track-A V2.2 deployment

The production object detector is D-FINE-S, trained with the Track-A V2.2
Common-640 protocol. Its class IDs are the canonical order in
`backend/ai/dfine_detector.py` (12 foreground classes, IDs 0-11).

## Checkpoint

Place the selected Track-A checkpoint at:

```text
backend/models/detection/dfine_s.pt
```

The current local deployment artifact is copied from
`common_640_v22__dfine_s__seed_44/best.pt`. Seed 44 is used because its selected
checkpoint has the highest validation fAP among the three D-FINE-S replicates;
the sealed-test scores are not used to select a deployment seed. The model
family decision remains D-FINE-S.

## Runtime contract

- Pinned upstream source: Peterande/D-FINE commit
  `956d1709314c2c6a4df6f34de232054578a7449f`.
- Model config: `configs/dfine/dfine_hgnetv2_s_coco.yml`.
- Architecture overrides: `num_classes=12`,
  `remap_mscoco_category=False`, `HGNetv2.pretrained=False`.
- Checkpoint payload: Track-A `selected_model` EMA state dict, loaded strictly.
- Input: centered 640x640 RGB letterbox, fill `(114,114,114)`, float `[0,1]`.
  D-FINE does not use ImageNet mean/std normalization in this Track-A run.
- Initial backend inference is FP32; no performance optimization is enabled here.
- Postprocessing preserves canonical IDs 0-11 and maps boxes back to source
  frame coordinates.
- Runtime score thresholds are class-aware: gun/knife use
  `WEAPON_DETECTION_THRESHOLD` (default `0.15`); all other classes retain
  `DFINE_CONFIDENCE` (default `0.25`). The lower weapon floor is not applied to
  ordinary object classes.

**Weapon-class validation caveat:** the frozen Track-A V2.2 manifest summary
contains zero verified-negative gun images in train and validation (only one
in the sealed-test aggregate; test images were not opened). The current 1,024-
image validation pilot therefore cannot establish gun false-positive rate. A
CPU sequence smoke test produced 88 gun-labelled boxes on one frame with no
clearly visible firearm. Keep D-FINE-S as the selected detector, but treat gun
outputs as unvalidated candidates until representative negative scenes have
human-verified annotations; do not use the current AP50 value as evidence of
weapon-alert precision.

## Environment

```dotenv
DFINE_ENABLED=true
DFINE_MODEL_PATH=models/detection/dfine_s.pt
DFINE_DEVICE=auto
DFINE_CONFIDENCE=0.25
WEAPON_DETECTION_THRESHOLD=0.15
```

The Docker image checks out the pinned D-FINE source into `/opt/dfine`. For local
development, `DFINE_SOURCE_ROOT` defaults to `training/.third_party/D-FINE`.
If that ignored third-party folder is absent in a fresh checkout, populate it
with the pinned source:

```powershell
git clone https://github.com/Peterande/D-FINE.git training/.third_party/D-FINE
git -C training/.third_party/D-FINE checkout --detach 956d1709314c2c6a4df6f34de232054578a7449f
```

The person tracking and face-recognition pipeline remains YOLOv8n + ByteTrack +
InsightFace. D-FINE handles generic 12-class detection. The independent
fire/smoke confirmation and explosion pipeline remains available.
`YoloByteTracker.detect_persons()` exposes predict-only raw person boxes without
track IDs for detection evaluation; `track_frame()` remains the ByteTrack path
used by live person/face tracking.

## Low-VRAM live webcam profile

For a GTX 1650 4 GB / 16 GB RAM workstation, the default live profile is:

```dotenv
LIVE_OBJECT_DETECTION_FPS=4
LIVE_FACE_RECOGNITION_FPS=5
LIVE_YOLO_IMAGE_SIZE=416
LIVE_YOLO_HALF=true
LIVE_FRAME_JPEG_QUALITY=85
LIVE_QA_ANALYSIS_FPS=1
```

YOLO person tracking still runs on each processed frame at 416 pixels; FP16 is
requested only when PyTorch reports CUDA availability. InsightFace samples each
person track at 5 Hz and reuses the last identity result between samples. D-FINE
keeps its trained 640-pixel FP32 input and runs at 4 Hz; its latest tracked boxes
are reused on intervening frames. The Flutter preview requests frames at 25 Hz,
while status and track metadata refresh at 2 Hz. Video Q&A frame indexing runs
at 1 Hz by default because its CPU-side analysis is expensive. Increase it on a
faster machine if needed. Set `LIVE_OBJECT_DETECTION_FPS=0` or
`LIVE_FACE_RECOGNITION_FPS=0` to disable the corresponding rate limit.

These settings reduce redundant inference and preview overhead. The achieved
end-to-end FPS still depends on camera resolution, CPU, GPU drivers, and the
number of people in view; verify the live FPS on the target GTX 1650 machine.

## Docker GPU quick start (PowerShell)

Run these commands from the repository root. Docker Desktop must have NVIDIA
GPU support enabled.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
if (-not (Test-Path .\backend\models\detection\dfine_s.pt)) {
    throw "Missing checkpoint: backend/models/detection/dfine_s.pt"
}

docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build
Invoke-RestMethod http://localhost:8000/health/readiness | ConvertTo-Json -Depth 8
docker compose -f docker-compose.yml -f docker-compose.gpu.yml logs -f backend
```

Readiness should report `status: ready` and `ai_assets.dfine: available`. The
model is loaded lazily on the first analyzed frame; the backend log then reports
the checkpoint path, selected device, 12 classes and model version. Open
`http://localhost:8080` to use the frontend. Uploaded-video analysis and Video
Q&A indexing can be tested without a camera attached to the container.

Live surveillance draws the generic D-FINE detections over the camera frame;
YOLO + ByteTrack continues to own person tracking. Generic live object boxes are
not currently emitted as separate gun/knife alerts. Uploaded-video analysis and
Video Q&A pass those detections through the threat/object mapping pipeline.
`HAZARD_DETECTION_ENABLED` is `false` by default in `docker/backend.env`, so
live fire/smoke/explosion confirmation and alert persistence remain disabled
until it is enabled. Enabling the hazard pipeline also requires the configured
explosion model to be present; readiness reports the missing asset otherwise.

To stop the stack without deleting its database/data/model volumes:

```powershell
docker compose -f docker-compose.yml -f docker-compose.gpu.yml down
```

### Webcam access on Windows

Docker Desktop does not automatically expose a Windows host webcam as a Linux
container camera device. For live webcam testing, either run the backend on the
Windows host with the backend dependencies and CUDA-enabled PyTorch installed,
or use a network camera/RTSP source accessible from the container. On a Linux
Docker host with a directly attached webcam, the backend service also needs the
camera device passed through (for example `/dev/video0`).
