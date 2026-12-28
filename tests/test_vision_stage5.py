"""Aşama 5 testleri: girişte/çıkışta poşet ayrımı ve GTX 1070 hibrit poşet motoru."""

from __future__ import annotations

import unittest

import numpy as np

from app.vision import BagDetection, BagOwnershipTracker, HybridBagEngine
from app.vision.bag_tracker import extract_bag_embedding


def _solid_bag(bgr: tuple[int, int, int], label: str, bbox=(10, 10, 50, 60), rel_area: float = 0.01) -> BagDetection:
    crop = np.full((40, 40, 3), bgr, dtype=np.uint8)
    return BagDetection(
        bbox=bbox,
        label=label,
        confidence=0.82,
        embedding=extract_bag_embedding(crop),
        rel_area=rel_area,
    )


class VisionStage5Tests(unittest.TestCase):
    def test_bag_ownership_existing_vs_new_bags(self) -> None:
        tracker = BagOwnershipTracker(match_threshold=0.78)
        blue_bag_in = _solid_bag((210, 60, 20), "handbag", rel_area=0.012)
        blue_bag_out = _solid_bag((205, 65, 22), "handbag", rel_area=0.011)
        white_store_bag = _solid_bag((242, 242, 242), "plastic_bag", rel_area=0.010)

        # Müşteri 1: 1 mavi çanta ile girer, aynı 1 mavi çanta ile çıkar -> 0 yeni
        tracker.record_entry_bags(1, [blue_bag_in])
        r1 = tracker.evaluate_exit(1, [blue_bag_out])
        self.assertEqual(r1["matched_existing_count"], 1)
        self.assertEqual(r1["new_bag_count"], 0)

        # Müşteri 2: 1 mavi çanta ile girer, mavi çanta + yeni beyaz poşetle çıkar -> 1 yeni
        tracker.record_entry_bags(2, [blue_bag_in])
        r2 = tracker.evaluate_exit(2, [blue_bag_out, white_store_bag])
        self.assertEqual(r2["matched_existing_count"], 1)
        self.assertEqual(r2["new_bag_count"], 1)

        # Müşteri 3: eli boş girer, 1 yeni beyaz poşetle çıkar -> 1 yeni
        tracker.record_entry_bags(3, [])
        r3 = tracker.evaluate_exit(3, [white_store_bag])
        self.assertEqual(r3["matched_existing_count"], 0)
        self.assertEqual(r3["new_bag_count"], 1)

    def test_hybrid_bag_engine_gpu_fp32_and_plastic_bag_cue(self) -> None:
        engine = HybridBagEngine(model_name="yolo11n.pt", imgsz=640)
        if engine.gpu_info["cuda_available"]:
            self.assertEqual(engine.device, "cuda:0")
            self.assertFalse(engine.use_fp16, "GTX 1070 Pascal SM 6.1 FP32 kullanmalıdır.")

        frame = np.full((360, 640, 3), 45, dtype=np.uint8)
        # Kişi kutusu yanında parlak beyaz alışveriş poşeti
        frame[200:255, 310:348] = (242, 242, 242)
        person = {"track_id": 5, "bbox": [240, 80, 325, 300]}

        res = engine.process_frame(frame, [person], entry_track_ids=(), exit_track_ids=(5,))
        self.assertGreater(res["inference_ms"], 0.0)
        self.assertGreaterEqual(len(res["bags_by_person"]["5"]), 1)
        self.assertEqual(res["exit_reports"][0]["new_bag_count"], 1)


if __name__ == "__main__":
    unittest.main()
