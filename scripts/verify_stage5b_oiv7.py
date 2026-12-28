"""Aşama 5B doğrulama: yolov8s-oiv7.pt (yerleşik Plastic bag) GTX 1070 FPS ve sınıf raporu."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.vision import HybridBagEngine, OIV7_BAG_MODEL  # noqa: E402


def main() -> None:
    engine = HybridBagEngine(model_name=OIV7_BAG_MODEL, imgsz=640)
    frame = np.full((360, 640, 3), 80, dtype=np.uint8)
    frame[200:255, 310:348] = (242, 242, 242)
    person = [{"track_id": 1, "bbox": [240, 80, 325, 300]}]

    for _ in range(5):
        engine.process_frame(frame, person)

    times_ms: list[float] = []
    t0 = time.perf_counter()
    for _ in range(50):
        res = engine.process_frame(frame, person)
        times_ms.append(float(res["inference_ms"]))
    total_s = time.perf_counter() - t0
    arr = np.array(times_ms, dtype=np.float64)

    report = {
        "model": OIV7_BAG_MODEL,
        "model_path": str(engine.model_path),
        "device": engine.device,
        "device_name": engine.gpu_info.get("device_name"),
        "use_fp16": engine.use_fp16,
        "resolved_bag_classes": engine.bag_class_map,
        "benchmark_50_frames": {
            "avg_ms": round(float(np.mean(arr)), 2),
            "p95_ms": round(float(np.percentile(arr, 95)), 2),
            "min_ms": round(float(np.min(arr)), 2),
            "max_ms": round(float(np.max(arr)), 2),
            "throughput_fps": round(50.0 / max(1e-3, total_s), 2),
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
