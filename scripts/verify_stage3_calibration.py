"""Aşama 3 doğrulama ve otomatik kalibrasyon / kamera kayma FPS ölçüm betiği."""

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

from app.vision import AutoCalibrator, CameraShiftMonitor  # noqa: E402


def _make_store_scene() -> np.ndarray:
    rng = np.random.default_rng(7)
    scene = rng.integers(55, 110, size=(360, 640, 3), dtype=np.uint8)
    for r in range(50, 210, 44):
        for c in range(30, 300, 56):
            color = tuple(int(v) for v in rng.integers(140, 245, size=3))
            scene[r : r + 32, c : c + 38] = color
    scene[28:325, 500:615] = (232, 235, 238)
    scene[28:325, 495:502] = (12, 12, 12)
    scene[28:325, 613:620] = (12, 12, 12)
    scene[190:245, 220:390] = (195, 175, 145)
    scene[188:194, 220:390] = (25, 25, 25)
    return scene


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
    cal = AutoCalibrator()
    scene = _make_store_scene()

    t0 = time.perf_counter()
    prop = cal.propose_from_frame(scene, camera_id="cam_main", track_points=[(0.82, 0.7), (0.79, 0.75)])
    propose_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    monitor = CameraShiftMonitor(shift_threshold_px=12.0, min_inlier_ratio=0.28, sustained_frames=3)
    monitor.set_reference(scene)

    t1 = time.perf_counter()
    for _ in range(50):
        monitor.check_frame(scene, camera_id="cam_main")
    check_total_s = time.perf_counter() - t1

    # Doğruluk testi: sabit=False, geçici engel=False, 60px kayma (3x)=True
    static_res = monitor.check_frame(scene, camera_id="cam_main")
    occluded = scene.copy()
    occluded[40:340, 120:260] = (30, 30, 30)
    occ_res = monitor.check_frame(occluded, camera_id="cam_main")
    monitor.check_frame(scene, camera_id="cam_main")
    shifted = np.roll(scene, shift=60, axis=1)
    monitor.check_frame(shifted, camera_id="cam_main")
    monitor.check_frame(shifted, camera_id="cam_main")
    shift_res = monitor.check_frame(shifted, calibrator=cal, camera_id="cam_main")

    live_info = {"available": False}
    snap = _try_live_snapshot()
    if snap is not None:
        tl = time.perf_counter()
        lp = cal.propose_from_frame(snap, camera_id="cam_main")
        live_ms = round((time.perf_counter() - tl) * 1000.0, 2)
        live_info = {
            "available": True,
            "resolution": [int(snap.shape[1]), int(snap.shape[0])],
            "propose_ms": live_ms,
            "proposal": lp.to_dict(),
        }

    report = {
        "auto_calibration_bench": {
            "propose_ms": propose_ms,
            "confidence": prop.confidence,
            "shelf_count": len(prop.shelf_zones),
            "entry_line": prop.entry_line,
        },
        "shift_monitor_bench": {
            "avg_check_ms": round((check_total_s / 50.0) * 1000.0, 2),
            "check_fps": round(50.0 / max(1e-3, check_total_s), 2),
            "static_false_alarm": static_res["shifted"],
            "transient_occlusion_false_alarm": occ_res["shifted"],
            "sustained_shift_detected": shift_res["shifted"],
            "measured_shift_px": shift_res["shift_px"],
            "inlier_ratio": shift_res["inlier_ratio"],
        },
        "live_camera_snapshot": live_info,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
