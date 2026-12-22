"""Provision the baseline models used by local and container installations."""

import hashlib
import shutil
import ssl
import sys
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

from backend.app.config import (
    INSIGHTFACE_MODEL_NAME,
    INSIGHTFACE_ROOT,
    SFACE_MODEL_PATH,
    WEAPON_YOLO_MODEL_PATH,
    YOLO_MODEL_PATH,
)

SFACE_URL = (
    "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/"
    "face_recognition_sface/face_recognition_sface_2021dec.onnx"
)
SFACE_SHA256 = "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"
YOLO_URL = "https://github.com/ultralytics/assets/releases/download/v8.4.0/yolov8n.pt"
YOLO_SHA256 = "f59b3d833e2ff32e194b5bb8e08d211dc7c5bdf144b90d2c8412c47ccfc83b36"
BUFFALO_L_URL = "https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip"
BUFFALO_L_DETECTOR = "det_10g.onnx"


def _model_file_present(path: Path) -> bool:
    # Exclude empty placeholders and Git LFS pointer files.
    return path.is_file() and path.stat().st_size >= 1024


def _download_context() -> ssl.SSLContext | None:
    if sys.platform == "win32":
        import truststore

        # Let Windows validate the chain and retrieve any missing intermediates.
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return None


def _install_model(
    name: str,
    destination: Path,
    url: str,
    *,
    sha256: str | None = None,
    archive_member: str | None = None,
) -> None:
    if _model_file_present(destination):
        print(f"Found {name}: {destination}")
        return

    print(f"Downloading {name} to {destination}", flush=True)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".model-download-", dir=destination.parent) as scratch:
            downloaded = Path(scratch) / "download"
            with urlopen(url, timeout=60, context=_download_context()) as source:
                with downloaded.open("wb") as target:
                    shutil.copyfileobj(source, target)

            model = downloaded
            if archive_member is not None:
                model = Path(scratch) / "weight"
                with ZipFile(downloaded) as archive, model.open("wb") as target:
                    with archive.open(archive_member) as source:
                        shutil.copyfileobj(source, target)

            if not _model_file_present(model):
                raise ValueError("the downloaded model file is incomplete")
            if sha256 is not None:
                with model.open("rb") as source:
                    if hashlib.file_digest(source, "sha256").hexdigest() != sha256:
                        raise ValueError("the downloaded model checksum does not match")

            # Stage on the destination filesystem and publish only complete weights.
            if not _model_file_present(destination):
                model.replace(destination)
    except (OSError, HTTPException, BadZipFile, KeyError, ValueError) as exc:
        raise RuntimeError(
            f"Could not install {name} at {destination}: {exc}\n"
            f"Retry setup or obtain the model from {url}."
        ) from exc
    print(f"Ready {name}: {destination}")


def setup_models() -> None:
    _install_model("OpenCV SFace", SFACE_MODEL_PATH, SFACE_URL, sha256=SFACE_SHA256)

    yolo_path = Path(YOLO_MODEL_PATH)
    if yolo_path.name == "yolov8n.pt":
        _install_model("YOLOv8n", yolo_path, YOLO_URL, sha256=YOLO_SHA256)
    elif not _model_file_present(yolo_path):
        raise RuntimeError(f"Provide the model configured by YOLO_MODEL_PATH: {yolo_path}")
    else:
        print(f"Found configured YOLO model: {yolo_path}")

    insightface_dir = INSIGHTFACE_ROOT / "models" / INSIGHTFACE_MODEL_NAME
    if INSIGHTFACE_MODEL_NAME == "buffalo_l":
        _install_model(
            "InsightFace buffalo_l face detector",
            insightface_dir / BUFFALO_L_DETECTOR,
            BUFFALO_L_URL,
            archive_member=BUFFALO_L_DETECTOR,
        )
    elif not any(_model_file_present(path) for path in insightface_dir.glob("*.onnx")):
        raise RuntimeError(f"Install the configured InsightFace model pack in {insightface_dir}")
    else:
        print(f"Found configured InsightFace model pack: {insightface_dir}")

    weapon_path = Path(WEAPON_YOLO_MODEL_PATH)
    if _model_file_present(weapon_path):
        print(f"Found optional weapon detector: {weapon_path}")
    else:
        print(f"Optional weapon detector unavailable. Place your trained checkpoint at {weapon_path}.")


if __name__ == "__main__":
    try:
        setup_models()
    except RuntimeError as error:
        sys.exit(str(error))
