"""Aşama 6 testleri: fiş kontrol uyarısı, tarafsız etiketleme ve AES-256 şifreli kısa klip."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from app.vision import EncryptedClipRecorder, ReceiptCheckEngine


class VisionStage6Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="gallus_vision_s6_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_receipt_check_matching_neutral_alert_and_encrypted_clip(self) -> None:
        recorder = EncryptedClipRecorder(self.tmpdir, retention_days=3)
        engine = ReceiptCheckEngine(recorder=recorder, match_window_sec=180.0, grace_after_exit_sec=10.0)

        for i in range(12):
            frame = np.full((180, 320, 3), (i * 15) % 255, dtype=np.uint8)
            engine.push_frame(frame)

        # Müşteri 1: 1 ürün + 1 yeni poşet + eşleşen fiş -> uyarı YOK
        engine.register_sale(
            sale_id=101,
            receipt_no="FIS-101",
            total_amount=240.0,
            item_count=1,
            sold_ts=120.0,
            cashier_name="Ayşe",
        )
        r1 = engine.evaluate_customer_exit(
            track_id=1,
            entry_ts=80.0,
            exit_ts=130.0,
            net_items_taken=1,
            new_bag_count=1,
            shelf_confidence=0.80,
            bag_confidence=0.75,
        )
        self.assertEqual(r1["status"], "receipt_matched")
        self.assertIsNone(r1["alert"])
        self.assertEqual(r1["matched_sale"]["receipt_no"], "FIS-101")

        # Müşteri 2: aynı fiş tekrar kullanılamaz -> 'Fiş Kontrol Et' uyarısı + şifreli klip
        r2 = engine.evaluate_customer_exit(
            track_id=2,
            entry_ts=90.0,
            exit_ts=135.0,
            net_items_taken=1,
            new_bag_count=1,
            shelf_confidence=0.80,
            bag_confidence=0.75,
        )
        self.assertEqual(r2["status"], "alert_raised")
        alert = r2["alert"]
        self.assertEqual(alert["kind"], "receipt_check_alert")
        self.assertEqual(alert["title"], "Fiş Kontrol Et")
        self.assertGreaterEqual(alert["confidence"], 0.70)
        self.assertIsNotNone(alert["clip_path"])

        # Tarafsız dil doğrulaması: asla hırsızlık etiketi olmamalı
        serialized = json.dumps(alert, ensure_ascii=False).lower()
        for forbidden in ("hırsız", "hirsiz", "theft", "stolen"):
            self.assertNotIn(forbidden, serialized)

        # Şifreli klip valid MP4 olarak çözülebilmeli
        meta, plain_mp4 = recorder.decrypt_clip(alert["clip_path"])
        self.assertEqual(meta["frame_count"], 12)
        self.assertIn(b"ftyp", plain_mp4[:64])

        # Müşteri 3: ürün ve yeni poşet yok -> uyarı yok
        r3 = engine.evaluate_customer_exit(
            track_id=3,
            entry_ts=100.0,
            exit_ts=140.0,
            net_items_taken=0,
            new_bag_count=0,
        )
        self.assertEqual(r3["status"], "no_items")

        # Kasiyer çözümü
        resolved = engine.resolve_alert(alert["alert_id"], "receipt_verified", resolved_by="Ayşe", note="Fiş doğrulandı")
        self.assertTrue(resolved["ok"])
        self.assertEqual(resolved["alert"]["status"], "receipt_verified")
        self.assertEqual(len(engine.list_alerts(include_resolved=False)), 0)


if __name__ == "__main__":
    unittest.main()
