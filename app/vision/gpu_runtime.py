"""GTX 1070 (Pascal SM 6.1) / CUDA 12.6 GPU çalışma zamanı doğrulayıcısı."""

from __future__ import annotations

import time
from typing import Any, Dict


def probe_gpu_runtime(run_kernel_check: bool = True) -> Dict[str, Any]:
    """PyTorch/CUDA durumunu ve Pascal SM 6.1 için doğru hassasiyet (FP32) politikasını döndürür."""
    info: Dict[str, Any] = {
        "torch_installed": False,
        "torch_version": None,
        "cuda_version": None,
        "cuda_available": False,
        "device": "cpu",
        "device_name": None,
        "compute_capability": None,
        "vram_total_mb": None,
        "use_fp16": False,
        "kernel_check_ok": False,
        "kernel_ms": None,
        "error": None,
    }
    try:
        import torch  # type: ignore
    except ImportError:
        info["error"] = "PyTorch kurulu değil (CPU moduna düşüldü)."
        return info

    info["torch_installed"] = True
    info["torch_version"] = str(getattr(torch, "__version__", ""))
    info["cuda_version"] = str(getattr(torch.version, "cuda", None) or "")

    try:
        cuda_ok = bool(torch.cuda.is_available())
    except Exception as exc:
        info["error"] = str(exc)
        return info

    if not cuda_ok:
        return info

    try:
        props = torch.cuda.get_device_properties(0)
        cap = (int(props.major), int(props.minor))
        vram_mb = round(props.total_memory / (1024 * 1024), 1)
        # Pascal (SM 6.1, GTX 1070) has no FP16 Tensor Cores; FP32 is faster and safer.
        use_fp16 = cap >= (7, 0)

        info.update(
            {
                "cuda_available": True,
                "device": "cuda:0",
                "device_name": str(props.name),
                "compute_capability": list(cap),
                "vram_total_mb": vram_mb,
                "use_fp16": use_fp16,
            }
        )

        if run_kernel_check:
            a = torch.randn((512, 512), device="cuda:0", dtype=torch.float32)
            # Warmup once before timing
            _ = a @ a
            torch.cuda.synchronize()
            t0 = time.perf_counter()
            _ = a @ a
            torch.cuda.synchronize()
            info["kernel_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            info["kernel_check_ok"] = True
    except Exception as exc:
        info["device"] = "cpu"
        info["cuda_available"] = False
        info["use_fp16"] = False
        info["error"] = str(exc)

    return info
