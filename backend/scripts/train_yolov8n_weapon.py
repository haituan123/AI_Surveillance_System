
"""Fine-tune YOLOv8n on a custom guns & knives dataset.

Optimized for NVIDIA GTX 1650 (4GB VRAM, 16GB RAM).
- Base model: YOLOv8n COCO pretrained
- Batch size: 4 (safer for 4GB VRAM)
- Image size: 640
- AMP: Enabled
- Best weights: backend/models/yolo/yolov8n_weapon.pt
"""

from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]

os.environ.setdefault(
    "YOLO_CONFIG_DIR",
    str(ROOT_DIR / "Ultralytics")
)

from ultralytics import YOLO


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fine-tune YOLOv8n for weapon detection"
    )

    parser.add_argument(
    "--data",
    type=str,
    default=r"D:\Code\AI_Surveillance_System\backend\data\weapon dataset\combined_gunsnknifes\data.yaml",
    help="Path to dataset data.yaml"
)

    parser.add_argument(
        "--base-model",
        type=str,
        default=str(
            ROOT_DIR
            / "backend"
            / "models"
            / "yolo"
            / "yolov8n.pt"
        ),
        help="Pretrained YOLOv8n weights"
    )

    parser.add_argument("--epochs", type=int, default=50)
    parser.add_argument("--batch", type=int, default=4)
    parser.add_argument("--imgsz", type=int, default=640)
    parser.add_argument("--device", type=str, default="0")

    return parser.parse_args()


def main() -> None:
    args = parse_args()

    data_yaml = Path(args.data).resolve()
    base_model = Path(args.base_model).resolve()

    # Validate dataset
    if not data_yaml.is_file():
        raise FileNotFoundError(
            f"Dataset config not found: {data_yaml}"
        )

    # Validate pretrained model
    if not base_model.is_file():
        raise FileNotFoundError(
            f"Base model not found: {base_model}"
        )

    output_dir = ROOT_DIR / "backend" / "models" / "yolo"
    output_dir.mkdir(parents=True, exist_ok=True)

    target_weights = output_dir / "yolov8n_weapon.pt"

    print("=" * 60)
    print("YOLOv8n WEAPON DETECTION TRAINING")
    print("=" * 60)
    print(f"Dataset: {data_yaml}")
    print(f"Base model: {base_model}")
    print(f"Epochs: {args.epochs}")
    print(f"Batch size: {args.batch}")
    print(f"Image size: {args.imgsz}")
    print(f"Device: {args.device}")
    print("=" * 60)

    model = YOLO(str(base_model))

    results = model.train(
        data=str(data_yaml),
        epochs=args.epochs,
        imgsz=args.imgsz,
        batch=args.batch,
        device=args.device,

        # Memory optimization
        amp=True,
        workers=2,
        cache=False,

        # Training configuration
        optimizer="auto",
        patience=15,
        cos_lr=True,
        close_mosaic=10,

        # Output
        project=str(ROOT_DIR / "runs" / "detect"),
        name="yolov8n_weapon",
        exist_ok=True,

        # Reproducibility
        seed=42,
        deterministic=True,

        # Validation
        val=True,
        plots=True,

        verbose=True,
    )

    best_pt = Path(results.save_dir) / "weights" / "best.pt"

    if best_pt.is_file():
        shutil.copy2(best_pt, target_weights)

        print("\nTraining completed successfully!")
        print(f"Best weights saved to: {target_weights}")
    else:
        print("\nTraining finished, but best.pt was not found.")
        print(f"Check training directory: {results.save_dir}")


if __name__ == "__main__":
    main()
