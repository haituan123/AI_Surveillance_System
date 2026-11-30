import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import backend.services.live_pipeline_profiler as profiler_module
from backend.services.live_pipeline_profiler import (
    build_gpu_runtime_warnings,
    collect_live_runtime_diagnostics,
)


class GpuRuntimeWarningTests(unittest.TestCase):
    def setUp(self):
        profiler_module._detect_nvidia_gpu_names.cache_clear()

    def tearDown(self):
        profiler_module._detect_nvidia_gpu_names.cache_clear()

    def test_warning_identifies_cpu_yolo_and_insightface_on_nvidia_system(self):
        warnings = build_gpu_runtime_warnings(
            {
                "nvidia_gpu_names": ["NVIDIA GeForce GTX 1650"],
                "yolo_actual_device": "cpu",
                "yolo_fallback_actual_device": "cpu",
                "insightface_actual_providers": {
                    "detection": ["CPUExecutionProvider"],
                    "recognition": ["CPUExecutionProvider"],
                },
            }
        )

        self.assertEqual(len(warnings), 1)
        self.assertIn("NVIDIA GeForce GTX 1650", warnings[0])
        self.assertIn("YOLO object detection", warnings[0])
        self.assertIn("InsightFace detection", warnings[0])
        self.assertIn("InsightFace recognition", warnings[0])
        self.assertIn("running on CPU", warnings[0])

    def test_warning_is_suppressed_without_detected_nvidia_gpu(self):
        warnings = build_gpu_runtime_warnings(
            {
                "nvidia_gpu_names": [],
                "cuda_available": True,
                "cuda_device_0": "AMD Radeon (ROCm)",
                "yolo_actual_device": "cpu",
                "insightface_actual_providers": {
                    "detection": ["CPUExecutionProvider"],
                },
            }
        )

        self.assertEqual(warnings, [])

    def test_warning_ignores_cuda_and_not_loaded_models(self):
        warnings = build_gpu_runtime_warnings(
            {
                "nvidia_gpu_names": ["NVIDIA GeForce RTX 5070"],
                "yolo_actual_device": "cuda:0",
                "yolo_fallback_actual_device": "not_loaded",
                "insightface_actual_providers": {
                    "detection": ["CUDAExecutionProvider", "CPUExecutionProvider"],
                    "recognition": "not_loaded",
                },
            }
        )

        self.assertEqual(warnings, [])

    def test_diagnostics_detect_nvidia_gpu_when_torch_cuda_is_unavailable(self):
        fake_torch = SimpleNamespace(
            __version__="2.7.0+cpu",
            version=SimpleNamespace(cuda=None),
            cuda=SimpleNamespace(
                is_available=lambda: False,
                device_count=lambda: 0,
            ),
        )
        fake_onnxruntime = SimpleNamespace(
            __version__="1.23.2",
            get_available_providers=lambda: ["CPUExecutionProvider"],
        )
        completed = SimpleNamespace(
            returncode=0,
            stdout="NVIDIA GeForce GTX 1650\n",
        )
        with (
            patch.dict(
                sys.modules,
                {"torch": fake_torch, "onnxruntime": fake_onnxruntime},
            ),
            patch.object(profiler_module.subprocess, "run", return_value=completed) as run,
        ):
            diagnostics = collect_live_runtime_diagnostics(
                SimpleNamespace(engine=SimpleNamespace()),
                None,
            )

        self.assertEqual(
            diagnostics["nvidia_gpu_names"],
            ["NVIDIA GeForce GTX 1650"],
        )
        self.assertFalse(diagnostics["cuda_available"])
        run.assert_called_once()

    def test_diagnostics_use_actual_ultralytics_and_insightface_runtime(self):
        class FakeSession:
            def get_providers(self):
                return ["CPUExecutionProvider"]

        class FakeEmbeddingManager:
            _app = SimpleNamespace(
                models={
                    "detection": SimpleNamespace(session=FakeSession()),
                    "recognition": SimpleNamespace(session=FakeSession()),
                }
            )

        class FakeTracker:
            device = None
            _live_image_size = 416
            _live_half = True
            _model = SimpleNamespace(
                predictor=SimpleNamespace(device="cuda:0")
            )

        runtime = SimpleNamespace(
            engine=SimpleNamespace(
                person_tracker=FakeTracker(),
                face_recognizer=SimpleNamespace(
                    embedding_manager=FakeEmbeddingManager()
                ),
            )
        )
        fake_torch = SimpleNamespace(
            __version__="2.7.0",
            version=SimpleNamespace(cuda="12.8"),
            cuda=SimpleNamespace(
                is_available=lambda: True,
                device_count=lambda: 1,
                get_device_name=lambda _index: "NVIDIA GeForce RTX 5070",
            ),
        )
        fake_onnxruntime = SimpleNamespace(
            __version__="1.23.2",
            get_available_providers=lambda: [
                "CUDAExecutionProvider",
                "CPUExecutionProvider",
            ],
        )
        with patch.dict(
            sys.modules,
            {"torch": fake_torch, "onnxruntime": fake_onnxruntime},
        ):
            diagnostics = collect_live_runtime_diagnostics(runtime, None)

        self.assertEqual(
            diagnostics["nvidia_gpu_names"],
            ["NVIDIA GeForce RTX 5070"],
        )
        self.assertEqual(diagnostics["yolo_actual_device"], "cuda:0")
        self.assertEqual(
            diagnostics["insightface_actual_providers"],
            {
                "detection": ["CPUExecutionProvider"],
                "recognition": ["CPUExecutionProvider"],
            },
        )


if __name__ == "__main__":
    unittest.main()
