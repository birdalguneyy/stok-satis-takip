"""Aşama 4 doğrulama ve GTX 1070 YOLO11n-Pose + Raf ROI FPS / doğruluk ölçüm betiği."""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

import cv2
import numpy as np

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.vision import HandObservation, ShelfInteractionAnalyzer, ShelfInteractionEngine  # noqa: E402


def _make_shelf_frame(*, with_product: bool) -> np.ndarray:
    frame = np.full((360, 640, 3), 65, dtype=np.uint8)
    frame[72:252, 64:320] = (90, 90, 95)
    frame[130:136, 64:320] = (45, 45, 48)
    frame[190:196, 64:320] = (45, 45, 48)
    if with_product:
        frame[82:128, 120:200] = (235, 195, 40)
        frame[92:118, 132:188] = (25, 40, 190)
        frame[100:110, 144:176] = (245, 245, 245)
    return frame


def _eval_deterministic_shelf() -> dict:
    shelf = [{"id": "raf_1", "name": "Ana Mama Rafı", "x": 0.10, "y": 0.20, "w": 0.40, "h": 0.50}]
    analyzer = ShelfInteractionAnalyzer(shelf, diff_threshold=8.0, edge_delta_threshold=0.008, settle_frames=2)
    full_f = _make_shelf_frame(with_product=True)
    empty_f = _make_shelf_frame(with_product=False)
    hand = [HandObservation(track_id=7, hand_side="right", wrist_norm=(0.25, 0.32), confidence=0.88)]

    analyzer.update(full_f, [], 1.0)
    analyzer.update(full_f, [], 1.2)
    analyzer.update(full_f, hand, 1.5)
    analyzer.update(full_f, [], 1.8)
    browse = analyzer.update(full_f, [], 2.0)

    analyzer.update(full_f, hand, 2.5)
    analyzer.update(empty_f, [], 2.8)
    take = analyzer.update(empty_f, [], 3.0)

    analyzer.update(empty_f, hand, 3.5)
    analyzer.update(full_f, [], 3.8)
    put = analyzer.update(full_f, [], 4.0)

    checks = [
        len(browse["events"]) == 0,
        len(take["events"]) == 1 and take["events"][0]["action"] == "taken",
        len(put["events"]) == 1 and put["events"][0]["action"] == "put_back",
        put["net_taken_by_track"].get(7) == 0,
    ]
    return {
        "browse_events": len(browse["events"]),
        "take_action": take["events"][0]["action"] if take["events"] else None,
        "put_back_action": put["events"][0]["action"] if put["events"] else None,
        "final_net_taken": put["net_taken_by_track"].get(7),
        "accuracy_pct": round((sum(checks) / len(checks)) * 100.0, 1),
    }


def _try_live_snapshot() -> np.ndarray | None:
    try:
        with urllib.request.urlopen("http://127.0.0.1:18429/api/camera/snapshot", timeout=2.0) as resp:
            if resp.status != 200:
                return None
            raw = resp.read()
        arr = np.frombuffer(raw, dtype=np.uint8)
        return cv2.imdecode(arr, cv2.IMREAD_COLOR)
    except Exception:
        return None


def main() -> None:
    shelf = [{"id": "raf_1", "name": "Ana Raf", "x": 0.10, "y": 0.20, "w": 0.40, "h": 0.50}]
    engine = ShelfInteractionEngine(shelf, model_name="yolo11n-pose.pt", imgsz=640)
    frame = _make_shelf_frame(with_product=True)

    for i in range(5):
        engine.process_frame(frame, now_ts=1.0 + i * 0.05)

    times_ms: list[float] = []
    t0 = time.perf_counter()
    for i in range(100):
        res = engine.process_frame(frame, now_ts=2.0 + i * 0.04)
        times_ms.append(float(res["inference_ms"]))
    total_s = time.perf_counter() - t0
    arr = np.array(times_ms, dtype=np.float64)

    live_info = {"available": False}
    snap = _try_live_snapshot()
    if snap is not None:
        live_res = engine.process_frame(snap, now_ts=time.time())
        live_info = {
            "available": True,
            "resolution": [int(snap.shape[1]), int(snap.shape[0])],
            "hands_detected": live_res["hands_detected"],
            "inference_ms": live_res["inference_ms"],
        }

    report = {
        "device": engine.hand_detector.device,
        "device_name": engine.hand_detector.gpu_info.get("device_name"),
        "use_fp16": engine.hand_detector.use_fp16,
        "model_path": str(engine.hand_detector.model_path),
        "benchmark_100_frames": {
            "avg_ms": round(float(np.mean(arr)), 2),
            "p95_ms": round(float(np.percentile(arr, 95)), 2),
            "min_ms": round(float(np.min(arr)), 2),
            "max_ms": round(float(np.max(arr)), 2),
            "throughput_fps": round(100.0 / max(1e-3, total_s), 2),
        },
        "deterministic_shelf": _eval_deterministic_shelf(),
        "live_camera_snapshot": live_info,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
