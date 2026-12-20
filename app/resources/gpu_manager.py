import warnings

warnings.filterwarnings("ignore", message=".*pynvml.*")

import pynvml


class GPUManager:
    def __init__(self):
        try:
            pynvml.nvmlInit()
            self._initialized = True
            self.device_count = pynvml.nvmlDeviceGetCount()
        except Exception:
            self._initialized = False
            self.device_count = 0

    def get_gpu_memory_info(self, device_index: int = 0) -> dict:
        if not self._initialized:
            return {"available": False, "error": "NVML not initialized"}

        if device_index >= self.device_count:
            return {"available": False, "error": f"Device {device_index} not found"}

        try:
            handle = pynvml.nvmlDeviceGetHandleByIndex(device_index)
            info = pynvml.nvmlDeviceGetMemoryInfo(handle)

            return {
                "available": True,
                "total_mb": info.total // (1024 * 1024),
                "free_mb": info.free // (1024 * 1024),
                "used_mb": info.used // (1024 * 1024),
                "utilization_percent": (info.used / info.total) * 100,
            }
        except Exception as e:
            return {"available": False, "error": str(e)}

    def get_system_memory_info(self) -> dict:
        import psutil

        mem = psutil.virtual_memory()
        return {
            "total_mb": mem.total // (1024 * 1024),
            "available_mb": mem.available // (1024 * 1024),
            "used_mb": mem.used // (1024 * 1024),
            "utilization_percent": mem.percent,
        }

    def get_resource_summary(self) -> dict:
        return {
            "gpu": self.get_gpu_memory_info(0),
            "system": self.get_system_memory_info(),
        }


gpu_manager = GPUManager()
