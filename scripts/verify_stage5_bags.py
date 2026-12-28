"""Aşama 5 doğrulama ve GTX 1070 hibrit poşet ayrımı FPS / doğruluk ölçüm betiği."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.vision import BagDetection, BagOwnershipTracker, HybridBagEngine  # noqa: E402
from app.vision.bag_tracker import extract_bag_embedding  # noqa: E402


def _solid_bag(bgr: tuple[int, int, int], label: str, rel_area: float = 0.01) -> BagDetection:
    crop = np.full((40, 40, 3), bgr, dtype=np.uint8)
    return BagDetection(
        bbox=(10, 10, 50, 60),
        label=label,
        confidence=0.82,
        embedding=extract_bag_embedding(crop),
        rel_area=rel_area,
    )


def _eval_deterministic_bags() -> dict:
    tracker = BagOwnershipTracker(match_threshold=0.78)
    blue_in = _solid_bag((210, 60, 20), "handbag", 0.012)
    blue_out = _solid_bag((205, 65, 22), "handbag", 0.011)
    white_new = _solid_bag((242, 242, 242), "plastic_bag", 0.010)

    tracker.record_entry_bags(1, [blue_in])
    r1 = tracker.evaluate_exit(1, [blue_out])
    tracker.record_entry_bags(2, [blue_in])
    r2 = tracker.evaluate_exit(2, [blue_out, white_new])
    tracker.record_entry_bags(3, [])
    r3 = tracker.evaluate_exit(3, [white_new])

    checks = [r1["new_bag_count"] == 0, r2["new_bag_count"] == 1, r3["new_bag_count"] == 1]
    return {
        "existing_only_new_count": r1["new_bag_count"],
        "existing_plus_new_count": r2["new_bag_count"],
        "empty_entry_new_count": r3["new_bag_count"],
        "accuracy_pct": round((sum(checks) / len(checks)) * 100.0, 1),
    }


def main() -> None:
    engine = HybridBagEngine(model_name="yolo11n.pt", imgsz=640)
    frame = np.full((360, 640, 3), 45, dtype=np.uint8)
    frame[200:255, 310:348] = (242, 242, 242)
    person = [{"track_id": 5, "bbox": [240, 80, 325, 300]}]

    for _ in range(5):
        engine.process_frame(frame, person)

    times_ms: list[float] = []
    t0 = time.perf_counter()
    for _ in range(100):
        res = engine.process_frame(frame, person)
        times_ms.append(float(res["inference_ms"]))
    total_s = time.perf_counter() - t0
    arr = np.array(times_ms, dtype=np.float64)

    report = {
        "device": engine.device,
        "device_name": engine.gpu_info.get("device_name"),
        "use_fp16": engine.use_fp16,
        "benchmark_100_frames": {
            "avg_ms": round(float(np.mean(arr)), 2),
            "p95_ms": round(float(np.percentile(arr, 95)), 2),
            "min_ms": round(float(np.min(arr)), 2),
            "max_ms": round(float(np.max(arr)), 2),
            "throughput_fps": round(100.0 / max(1e-3, total_s), 2),
        },
        "deterministic_bags": _eval_deterministic_bags(),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
