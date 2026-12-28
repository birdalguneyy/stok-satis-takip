"""Aşama 1 doğrulama ve GPU / FPS ölçüm betiği."""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.vision import CameraManager, CameraSpec, EncryptedClipRecorder, probe_gpu_runtime  # noqa: E402


def main() -> None:
    report: dict = {}

    # 1) GPU / CUDA 12.6 kontrolü
    report["gpu"] = probe_gpu_runtime(run_kernel_check=True)

    # 2) Kamera yakalama akışı FPS ölçümü (sentetik 640x360 kaynak)
    counter = [0]

    def synth_frame() -> np.ndarray:
        counter[0] += 1
        img = np.full((360, 640, 3), 40, dtype=np.uint8)
        x = (counter[0] * 12) % 580
        img[100:260, x : x + 60] = (40, 180, 220)
        return img

    mgr = CameraManager()
    mgr.add_camera(
        CameraSpec(camera_id="cam_bench", name="Benchmark Kamera"),
        source_override=synth_frame,
        target_fps=30.0,
        auto_start=True,
    )
    time.sleep(1.0)
    cam_stats = mgr.get_all_stats()["cam_bench"]
    mgr.stop_all()
    report["camera_stream_bench"] = cam_stats

    # 3) AES-256-GCM şifreli yerel klip yazma & çözme hızı
    with tempfile.TemporaryDirectory(prefix="gallus_s1_bench_") as td:
        rec = EncryptedClipRecorder(td, retention_days=3)
        frames = [synth_frame() for _ in range(30)]
        t0 = time.perf_counter()
        saved = rec.write_encrypted_clip(frames, camera_id="cam_main", fps=15.0, tag="bench")
        write_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        t1 = time.perf_counter()
        meta, plain = rec.decrypt_clip(saved["path"])
        decrypt_ms = round((time.perf_counter() - t1) * 1000.0, 2)
        report["encrypted_recorder_bench"] = {
            "frames": meta["frame_count"],
            "encrypted_bytes": saved["encrypted_size"],
            "plain_bytes": len(plain),
            "write_encrypt_ms": write_ms,
            "decrypt_ms": decrypt_ms,
            "retention_days": rec.retention_days,
        }

    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
