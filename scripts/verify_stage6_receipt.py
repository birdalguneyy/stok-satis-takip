"""Aşama 6 doğrulama betiği: fiş eşleştirme doğruluğu ve şifreli klip hız ölçümü."""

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

from app.vision import EncryptedClipRecorder, ReceiptCheckEngine  # noqa: E402


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="gallus_s6_bench_") as td:
        rec = EncryptedClipRecorder(td, retention_days=3)
        eng = ReceiptCheckEngine(recorder=rec, match_window_sec=180.0, grace_after_exit_sec=10.0)
        for i in range(25):
            eng.push_frame(np.full((240, 320, 3), (i * 10) % 255, dtype=np.uint8))

        eng.register_sale(sale_id=1, receipt_no="FIS-1", total_amount=150.0, item_count=1, sold_ts=100.0)
        r1 = eng.evaluate_customer_exit(track_id=1, entry_ts=60.0, exit_ts=110.0, net_items_taken=1, new_bag_count=1)

        t0 = time.perf_counter()
        r2 = eng.evaluate_customer_exit(
            track_id=2,
            entry_ts=70.0,
            exit_ts=115.0,
            net_items_taken=1,
            new_bag_count=1,
            shelf_confidence=0.80,
            bag_confidence=0.75,
        )
        alert_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        r3 = eng.evaluate_customer_exit(track_id=3, entry_ts=80.0, exit_ts=120.0, net_items_taken=0, new_bag_count=0)

        t1 = time.perf_counter()
        meta, plain = rec.decrypt_clip(r2["alert"]["clip_path"])
        decrypt_ms = round((time.perf_counter() - t1) * 1000.0, 2)

        r4 = eng.resolve_alert(r2["alert"]["alert_id"], "receipt_verified", resolved_by="Kasiyer")
        serialized = json.dumps(r2["alert"], ensure_ascii=False).lower()
        neutral_ok = not any(w in serialized for w in ("hırsız", "hirsiz", "theft", "stolen"))

        checks = [
            r1["status"] == "receipt_matched",
            r2["status"] == "alert_raised",
            r3["status"] == "no_items",
            r4["ok"] and r4["alert"]["status"] == "receipt_verified",
            neutral_ok,
        ]
        print(
            json.dumps(
                {
                    "scenarios_accuracy_pct": round((sum(checks) / len(checks)) * 100.0, 1),
                    "neutral_labeling_verified": neutral_ok,
                    "alert_title": r2["alert"]["title"],
                    "combined_confidence": r2["alert"]["confidence"],
                    "encrypted_clip_frames": meta["frame_count"],
                    "encrypted_clip_plain_bytes": len(plain),
                    "alert_and_encrypt_ms": alert_ms,
                    "clip_decrypt_ms": decrypt_ms,
                },
                ensure_ascii=False,
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
