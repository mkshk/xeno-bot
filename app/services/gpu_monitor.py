import logging
from typing import Any, Optional

import psutil

from app.core.config import settings

logger = logging.getLogger(__name__)


class GpuMonitor:
    """Reads GPU utilisation/memory through NVML, degrading cleanly without a GPU."""

    def __init__(self, device_index: int = 0, total_vram_mb: int | None = None):
        self.device_index = device_index
        self.total_vram_mb = total_vram_mb or settings.gpu_total_vram_mb
        self._nvml = None
        self._handle = None
        self._init_tried = False

    def _ensure_init(self) -> bool:
        if self._init_tried:
            return self._handle is not None
        self._init_tried = True
        try:
            import warnings

            warnings.filterwarnings("ignore", message=".*pynvml.*")
            import pynvml

            pynvml.nvmlInit()
            self._nvml = pynvml
            self._handle = pynvml.nvmlDeviceGetHandleByIndex(self.device_index)
            return True
        except Exception as exc:  # noqa: BLE001 - no GPU / driver on dev machines
            logger.info("NVML unavailable, GPU metrics disabled: %s", exc)
            self._handle = None
            return False

    def snapshot(self) -> dict[str, Any]:
        base: dict[str, Any] = {"available": False, "total_vram_mb": self.total_vram_mb}
        try:
            cpu = psutil.cpu_percent(interval=None)
            ram = psutil.virtual_memory()
            base["cpu_percent"] = cpu
            base["ram_used_mb"] = round((ram.total - ram.available) / (1024 * 1024))
            base["ram_total_mb"] = round(ram.total / (1024 * 1024))
        except Exception:  # noqa: BLE001
            pass
        if not self._ensure_init():
            base["reason"] = "NVML not available"
            return base
        try:
            nvml = self._nvml
            handle = self._handle
            mem = nvml.nvmlDeviceGetMemoryInfo(handle)
            util = nvml.nvmlDeviceGetUtilizationRates(handle)
            name = nvml.nvmlDeviceGetName(handle)
            if isinstance(name, bytes):
                name = name.decode()
            result: dict[str, Any] = {
                **base,
                "available": True,
                "name": name,
                "total_vram_mb": int(mem.total / (1024 * 1024)),
                "used_vram_mb": int(mem.used / (1024 * 1024)),
                "free_vram_mb": int(mem.free / (1024 * 1024)),
                "utilization_pct": int(util.gpu),
                "memory_utilization_pct": int(util.memory),
            }
            try:
                result["temperature_c"] = int(nvml.nvmlDeviceGetTemperature(handle, nvml.NVML_TEMPERATURE_GPU))
            except Exception:  # noqa: BLE001
                pass
            try:
                result["power_w"] = round(nvml.nvmlDeviceGetPowerUsage(handle) / 1000.0, 1)
            except Exception:  # noqa: BLE001
                pass
            return result
        except Exception as exc:  # noqa: BLE001
            base["reason"] = f"NVML read failed: {exc}"
            return base

    def process_usage(self) -> list[dict[str, Any]]:
        if not self._ensure_init():
            return []
        try:
            nvml = self._nvml
            handle = self._handle
            procs = nvml.nvmlDeviceGetComputeRunningProcesses(handle)
            return [{"pid": p.pid, "used_vram_mb": int((p.usedGpuMemory or 0) / (1024 * 1024))} for p in procs]
        except Exception:  # noqa: BLE001
            return []


_monitor: Optional[GpuMonitor] = None


def get_gpu_monitor() -> GpuMonitor:
    global _monitor
    if _monitor is None:
        _monitor = GpuMonitor()
    return _monitor


def set_gpu_monitor(monitor: GpuMonitor | None) -> None:
    global _monitor
    _monitor = monitor
