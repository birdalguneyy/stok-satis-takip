"""Aşama 2 doğrulama ve GTX 1070 YOLO11n + ByteTrack FPS / doğruluk ölçüm betiği."""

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

from app.vision import EntryLine, LineCrossingCounter, YoloByteTrackPeopleCounter  # noqa: E402


def _eval_deterministic_counting() -> dict:
    counter = LineCrossingCounter(
        EntryLine(p1=(0.66, 0.08), p2=(0.66, 0.92), inside_side="left", deadband_norm=0.015),
        min_side_frames=2,
        max_track_age_sec=3.0,
    )
    shape = (360, 640, 3)

    def bx(xn: float) -> tuple[int, int, int, int]:
        cx = int(xn * 640)
        return (max(0, cx - 20), 100, min(639, cx + 20), 315)

    # 2 giriş, 1 çıkış, 1 jitter (sayılmamalı), 1 passerby
    counter.update([(1, bx(0.80), 0.9), (2, bx(0.85), 0.9), (3, bx(0.80), 0.9), (4, bx(0.90), 0.9)], shape, 1.0)
    counter.update([(1, bx(0.55), 0.9), (2, bx(0.50), 0.9), (3, bx(0.655), 0.9)], shape, 1.5)
    counter.update([(1, bx(0.52), 0.9), (2, bx(0.48), 0.9), (3, bx(0.63), 0.9)], shape, 2.0)
    counter.update([(1, bx(0.50), 0.9), (2, bx(0.45), 0.9), (3, bx(0.75), 0.9)], shape, 2.5)
    counter.update([(1, bx(0.78), 0.9), (2, bx(0.45), 0.9)], shape, 3.0)
    counter.update([(1, bx(0.82), 0.9), (2, bx(0.45), 0.9)], shape, 3.5)
    res = counter.update([(2, bx(0.45), 0.9)], shape, 6.0)

    expected = {"entries": 2, "exits": 1, "current_inside": 1, "passerbys": 2}
    actual = {k: res[k] for k in expected}
    correct = sum(1 for k in expected if actual[k] == expected[k])
    return {
        "expected": expected,
        "actual": actual,
        "accuracy_pct": round((correct / len(expected)) * 100.0, 1),
    }


def _try_live_snapshot() -> np.ndarray | None:
    try:
        with urllib.request.urlopen("http://127.0.0.1:18429/api/camera/snapshot", timeout=2.0) as resp:
            if resp.status != 200:
                return None
            raw = resp.read()
        arr = np.frombuffer(raw, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        return img
    except Exception:
        return None


def main() -> None:
    engine = YoloByteTrackPeopleCounter(model_name="yolo11n.pt", imgsz=640)
    frame = np.full((360, 640, 3), 90, dtype=np.uint8)
    frame[90:320, 260:350] = (50, 130, 190)

    # Warmup
    for i in range(5):
        engine.process_frame(frame, now_ts=1.0 + i * 0.05)

    times_ms: list[float] = []
    t_start = time.perf_counter()
    for i in range(100):
        res = engine.process_frame(frame, now_ts=2.0 + i * 0.04)
        times_ms.append(float(res["inference_ms"]))
    total_s = time.perf_counter() - t_start

    arr = np.array(times_ms, dtype=np.float64)
    live_info = {"available": False}
    snap = _try_live_snapshot()
    if snap is not None:
        engine.reset()
        live_res = engine.process_frame(snap, now_ts=time.time())
        live_info = {
            "available": True,
            "resolution": [int(snap.shape[1]), int(snap.shape[0])],
            "people_detected": live_res["detections_count"],
            "inference_ms": live_res["inference_ms"],
        }

    report = {
        "device": engine.device,
        "device_name": engine.gpu_info.get("device_name"),
        "compute_capability": engine.gpu_info.get("compute_capability"),
        "use_fp16": engine.use_fp16,
        "model_path": str(engine.model_path),
        "benchmark_100_frames": {
            "avg_ms": round(float(np.mean(arr)), 2),
            "p95_ms": round(float(np.percentile(arr, 95)), 2),
            "min_ms": round(float(np.min(arr)), 2),
            "max_ms": round(float(np.max(arr)), 2),
            "throughput_fps": round(100.0 / max(1e-3, total_s), 2),
        },
        "deterministic_counting": _eval_deterministic_counting(),
        "live_camera_snapshot": live_info,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
