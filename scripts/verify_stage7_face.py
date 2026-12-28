"""Aşama 7 doğrulama: YuNet + SFace hız ölçümü, rıza anahtarı ve kalıcı silme raporu."""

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

from app.vision import CustomerFaceVault, FaceRecognitionEngine  # noqa: E402


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="gallus_s7_bench_") as td:
        vault = CustomerFaceVault(td, require_explicit_consent=False)
        engine = FaceRecognitionEngine(vault=vault)
        frame = np.full((360, 640, 3), 110, dtype=np.uint8)

        for _ in range(3):
            engine.identify_frame(frame)

        times_ms: list[float] = []
        t0 = time.perf_counter()
        for _ in range(50):
            r = engine.identify_frame(frame)
            times_ms.append(float(r["inference_ms"]))
        total_s = time.perf_counter() - t0
        arr = np.array(times_ms, dtype=np.float64)

        rng = np.random.default_rng(7)
        emb = rng.normal(size=128).astype(np.float32)
        test_ok = vault.enroll_embedding(customer_id="c1", display_name="Test", embedding=emb, consent_given=False)["ok"]
        vault.set_require_explicit_consent(True)
        live_blocked = not vault.enroll_embedding(customer_id="c2", display_name="No", embedding=emb, consent_given=False)["ok"]
        deleted = vault.revoke_and_delete("c1") and vault.match_embedding(emb) is None

        print(
            json.dumps(
                {
                    "yunet_model": str(engine.yunet_path),
                    "sface_model": str(engine.sface_path),
                    "benchmark_50_frames_640x360": {
                        "avg_ms": round(float(np.mean(arr)), 2),
                        "p95_ms": round(float(np.percentile(arr, 95)), 2),
                        "throughput_fps": round(50.0 / max(1e-3, total_s), 2),
                    },
                    "consent_gate_checks": {
                        "test_mode_allows_without_consent": test_ok,
                        "live_mode_blocks_without_consent": live_blocked,
                        "revoke_deletes_permanently": deleted,
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
