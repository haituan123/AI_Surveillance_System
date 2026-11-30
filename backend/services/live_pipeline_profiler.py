import json
import logging
import platform
import subprocess
import sys
from collections import deque
from collections.abc import Callable
from functools import lru_cache
from math import ceil, isfinite
from time import perf_counter


class LivePipelineProfiler:
    """Collect bounded per-stage latency samples for opt-in live diagnostics."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        logger: logging.Logger | None = None,
        clock: Callable[[], float] = perf_counter,
        report_interval_seconds: float = 10.0,
        window_size: int = 120,
    ) -> None:
        if not isfinite(report_interval_seconds) or report_interval_seconds <= 0:
            raise ValueError("Profiler report interval must be finite and positive")
        if window_size <= 0:
            raise ValueError("Profiler window size must be positive")
        self.enabled = bool(enabled)
        self.logger = logger or logging.getLogger(__name__)
        self.clock = clock
        self.report_interval_seconds = float(report_interval_seconds)
        self.window_size = int(window_size)
        self._samples: dict[str, deque[float]] = {}
        self._last_sample_at: dict[str, float] = {}
        self._metadata: dict[str, object] = {}
        self._last_report_at = self.clock()

    def record(self, stage: str, duration_seconds: float) -> None:
        if not self.enabled:
            return
        stage_name = str(stage).strip()
        duration = float(duration_seconds)
        if not stage_name:
            raise ValueError("Profiler stage name cannot be empty")
        if not isfinite(duration) or duration < 0:
            raise ValueError("Profiler duration must be finite and non-negative")
        samples = self._samples.get(stage_name)
        if samples is None:
            samples = deque(maxlen=self.window_size)
            self._samples[stage_name] = samples
        samples.append(duration * 1000.0)
        self._last_sample_at[stage_name] = self.clock()

    def set_metadata(self, name: str, value: object) -> None:
        if not self.enabled:
            return
        key = str(name).strip()
        if not key:
            raise ValueError("Profiler metadata name cannot be empty")
        self._metadata[key] = value

    def snapshot(self) -> dict[str, dict[str, int | float]]:
        summary: dict[str, dict[str, int | float]] = {}
        for stage, samples in sorted(self._samples.items()):
            values = sorted(samples)
            if not values:
                continue
            summary[stage] = {
                "count": len(values),
                "mean_ms": round(sum(values) / len(values), 3),
                "p50_ms": self._percentile(values, 0.50),
                "p95_ms": self._percentile(values, 0.95),
                "max_ms": round(values[-1], 3),
                "last_sample_age_seconds": round(
                    max(0.0, self.clock() - self._last_sample_at[stage]),
                    3,
                ),
            }
        return summary

    def report(self, *, force: bool = False) -> bool:
        if not self.enabled or not self._samples:
            return False
        now = self.clock()
        if not force and now - self._last_report_at < self.report_interval_seconds:
            return False
        self._last_report_at = now
        try:
            self.logger.info(
                "LIVE_PIPELINE_PROFILE %s",
                json.dumps(
                    {"metadata": self._metadata, "stages": self.snapshot()},
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
        except Exception:  # noqa: BLE001 - profiling must never affect surveillance
            return False
        return True

    @staticmethod
    def _percentile(sorted_values: list[float], percentile: float) -> float:
        index = max(0, ceil(percentile * len(sorted_values)) - 1)
        return round(sorted_values[index], 3)


def collect_live_runtime_diagnostics(
    runtime: object,
    object_detector: object | None,
    fallback_detector: object | None = None,
) -> dict[str, object]:
    """Describe the devices/providers actually visible after model warm-up."""
    diagnostics: dict[str, object] = {
        "python_executable": sys.executable,
        "python_version": platform.python_version(),
    }
    nvidia_gpu_names = _detect_nvidia_gpu_names()
    diagnostics["nvidia_gpu_names"] = list(nvidia_gpu_names)
    diagnostics["nvidia_gpu_detected"] = bool(nvidia_gpu_names)
    torch = sys.modules.get("torch")
    if torch is not None:
        diagnostics["torch_version"] = torch.__version__
        diagnostics["torch_cuda_version"] = torch.version.cuda
        diagnostics["cuda_available"] = bool(torch.cuda.is_available())
        if torch.cuda.is_available():
            diagnostics["cuda_device_count"] = torch.cuda.device_count()
            diagnostics["cuda_device_0"] = torch.cuda.get_device_name(0)
    else:
        diagnostics["torch_state"] = "not_loaded"

    ort = sys.modules.get("onnxruntime")
    if ort is not None:
        diagnostics["onnxruntime_version"] = ort.__version__
        diagnostics["onnxruntime_available_providers"] = ort.get_available_providers()
    else:
        diagnostics["onnxruntime_state"] = "not_loaded"

    engine = getattr(runtime, "engine", None)
    person_tracker = getattr(engine, "person_tracker", None)
    diagnostics["yolo_configured_device"] = (
        getattr(person_tracker, "device", None) or "auto"
    )
    diagnostics["yolo_live_image_size"] = getattr(
        person_tracker,
        "_live_image_size",
        None,
    )
    diagnostics["yolo_live_half"] = getattr(person_tracker, "_live_half", None)
    diagnostics["yolo_actual_device"] = _model_device(
        getattr(person_tracker, "_model", None)
    )
    fallback_tracker = (
        fallback_detector if fallback_detector is not None else person_tracker
    )
    diagnostics["yolo_fallback_actual_device"] = _model_device(
        getattr(fallback_tracker, "_object_model", None)
    )

    face_recognizer = getattr(engine, "face_recognizer", None)
    embedding_manager = getattr(face_recognizer, "embedding_manager", None)
    app = (
        getattr(type(embedding_manager), "_app", None)
        if embedding_manager is not None
        else None
    )
    if app is None:
        diagnostics["insightface_actual_providers"] = "not_loaded"
    else:
        providers: dict[str, list[str] | str] = {}
        for model_name, model in getattr(app, "models", {}).items():
            session = getattr(model, "session", None)
            get_providers = getattr(session, "get_providers", None)
            providers[str(model_name)] = (
                list(get_providers()) if callable(get_providers) else "not_exposed"
            )
        diagnostics["insightface_actual_providers"] = providers

    if object_detector is None:
        diagnostics["dfine_configured_device"] = "disabled_or_fallback"
        diagnostics["dfine_actual_device"] = None
    else:
        diagnostics["dfine_configured_device"] = getattr(
            object_detector,
            "device",
            None,
        )
        actual_device = getattr(object_detector, "_device", None)
        diagnostics["dfine_actual_device"] = (
            str(actual_device) if actual_device is not None else "not_loaded"
        )
    return diagnostics


def build_gpu_runtime_warnings(diagnostics: dict[str, object]) -> list[str]:
    """Describe CPU inference components when an NVIDIA GPU is present."""
    raw_gpu_names = diagnostics.get("nvidia_gpu_names")
    if isinstance(raw_gpu_names, (list, tuple)):
        gpu_names = [
            name.strip()
            for name in raw_gpu_names
            if isinstance(name, str) and name.strip()
        ]
    else:
        gpu_names = []
    if not gpu_names:
        return []

    cpu_components: list[str] = []
    for key, label in (
        ("yolo_actual_device", "YOLO person detection"),
        ("yolo_fallback_actual_device", "YOLO object detection"),
    ):
        device = diagnostics.get(key)
        if isinstance(device, str) and device.strip().lower().startswith("cpu"):
            cpu_components.append(label)

    face_providers = diagnostics.get("insightface_actual_providers")
    if isinstance(face_providers, dict):
        for model_name in ("detection", "recognition"):
            providers = face_providers.get(model_name)
            if (
                isinstance(providers, (list, tuple))
                and providers
                and providers[0] == "CPUExecutionProvider"
            ):
                cpu_components.append(f"InsightFace {model_name}")

    if not cpu_components:
        return []

    if sys.platform == "win32":
        setup_hint = (
            r"On Windows, run `.\scripts\setup.ps1 -SkipFlutter -Gpu` "
            "and restart the backend"
        )
    elif sys.platform.startswith("linux"):
        setup_hint = (
            "On Linux/Docker, install the CUDA-enabled PyTorch/ONNX Runtime "
            "profile and expose the NVIDIA GPU to the process/container"
        )
    else:
        setup_hint = "check the CUDA-enabled PyTorch/ONNX Runtime installation"

    component_text = ", ".join(cpu_components)
    verb = "is" if len(cpu_components) == 1 else "are"
    return [
        f"NVIDIA GPU detected ({', '.join(gpu_names)}), but {component_text} "
        f"{verb} running on CPU. This can severely reduce live FPS; {setup_hint}."
    ]


@lru_cache(maxsize=1)
def _detect_nvidia_gpu_names() -> tuple[str, ...]:
    """Detect NVIDIA hardware even when the installed PyTorch build is CPU-only."""
    torch = sys.modules.get("torch")
    cuda = getattr(torch, "cuda", None)
    torch_cuda_version = getattr(getattr(torch, "version", None), "cuda", None)
    is_available = getattr(cuda, "is_available", None)
    if torch_cuda_version is not None and callable(is_available):
        try:
            if is_available():
                device_count = int(cuda.device_count())
                names = tuple(
                    str(cuda.get_device_name(index)).strip()
                    for index in range(device_count)
                )
                names = tuple(name for name in names if name)
                if names:
                    return names
        except Exception:  # noqa: BLE001 - fall back to the driver utility
            pass

    command_options: dict[str, object] = {
        "capture_output": True,
        "check": False,
        "text": True,
        "timeout": 2.0,
    }
    if sys.platform == "win32":
        command_options["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            **command_options,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    if result.returncode != 0:
        return ()
    return tuple(
        line.strip()
        for line in (result.stdout or "").splitlines()
        if line.strip()
    )


def _model_device(model: object | None) -> str:
    if model is None:
        return "not_loaded"
    predictor = getattr(model, "predictor", None)
    predictor_device = getattr(predictor, "device", None)
    if predictor_device is not None:
        return str(predictor_device)
    predictor_model = getattr(predictor, "model", None)
    predictor_model_device = getattr(predictor_model, "device", None)
    if predictor_model_device is not None:
        return str(predictor_model_device)
    inner_model = getattr(model, "model", None)
    device = getattr(inner_model, "device", None)
    if device is not None:
        return str(device)
    parameters = getattr(inner_model, "parameters", None)
    if callable(parameters):
        try:
            return str(next(parameters()).device)
        except (StopIteration, AttributeError, TypeError):
            pass
    return "unknown"
