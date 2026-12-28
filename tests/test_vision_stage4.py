"""Aşama 4 testleri: YOLO11n-Pose el/bilek takibi ve raftan ürün alma / geri koyma."""

from __future__ import annotations

import unittest

import numpy as np

from app.vision import HandObservation, ShelfInteractionAnalyzer, ShelfInteractionEngine


def _make_shelf_frame(*, with_product: bool) -> np.ndarray:
    frame = np.full((360, 640, 3), 65, dtype=np.uint8)
    # Raf bölgesi: x=0.10..0.50 (64..320), y=0.20..0.70 (72..252)
    frame[72:252, 64:320] = (90, 90, 95)
    # Sabit referans çizgileri (raf panelleri)
    frame[130:136, 64:320] = (45, 45, 48)
    frame[190:196, 64:320] = (45, 45, 48)
    if with_product:
        # Belirgin kenar ve dokulu mama paketi
        frame[82:128, 120:200] = (235, 195, 40)
        frame[92:118, 132:188] = (25, 40, 190)
        frame[100:110, 144:176] = (245, 245, 245)
    return frame


class VisionStage4Tests(unittest.TestCase):
    def test_shelf_browse_take_and_putback_accuracy(self) -> None:
        shelf = [{"id": "raf_1", "name": "Ana Mama Rafı", "x": 0.10, "y": 0.20, "w": 0.40, "h": 0.50}]
        analyzer = ShelfInteractionAnalyzer(shelf, diff_threshold=8.0, edge_delta_threshold=0.008, settle_frames=2)

        full_frame = _make_shelf_frame(with_product=True)
        empty_frame = _make_shelf_frame(with_product=False)
        hand_in = [HandObservation(track_id=7, hand_side="right", wrist_norm=(0.25, 0.32), confidence=0.88)]

        # Referans başlat
        analyzer.update(full_frame, [], 1.0)
        analyzer.update(full_frame, [], 1.2)

        # 1) Sadece bakıp çıkma -> 0 olay
        analyzer.update(full_frame, hand_in, 1.5)
        analyzer.update(full_frame, [], 1.8)
        r_browse = analyzer.update(full_frame, [], 2.0)
        self.assertEqual(len(r_browse["events"]), 0)

        # 2) Ürün alma -> taken, net=1
        analyzer.update(full_frame, hand_in, 2.5)
        analyzer.update(empty_frame, [], 2.8)
        r_take = analyzer.update(empty_frame, [], 3.0)
        self.assertEqual(len(r_take["events"]), 1)
        self.assertEqual(r_take["events"][0]["action"], "taken")
        self.assertEqual(r_take["events"][0]["track_id"], 7)
        self.assertEqual(r_take["net_taken_by_track"][7], 1)

        # 3) Geri koyma -> put_back, net=0
        analyzer.update(empty_frame, hand_in, 3.5)
        analyzer.update(full_frame, [], 3.8)
        r_put = analyzer.update(full_frame, [], 4.0)
        self.assertEqual(len(r_put["events"]), 1)
        self.assertEqual(r_put["events"][0]["action"], "put_back")
        self.assertEqual(r_put["net_taken_by_track"][7], 0)

    def test_yolo_pose_gpu_inference_and_fp32_policy(self) -> None:
        shelf = [{"id": "raf_1", "name": "Ana Raf", "x": 0.10, "y": 0.20, "w": 0.40, "h": 0.50}]
        engine = ShelfInteractionEngine(shelf, model_name="yolo11n-pose.pt", imgsz=640)
        if engine.hand_detector.gpu_info["cuda_available"]:
            self.assertEqual(engine.hand_detector.device, "cuda:0")
            self.assertFalse(engine.hand_detector.use_fp16, "GTX 1070 Pascal SM 6.1 FP32 kullanmalıdır.")

        frame = _make_shelf_frame(with_product=True)
        last = None
        for i in range(5):
            last = engine.process_frame(frame, now_ts=10.0 + i * 0.1)
        self.assertIsNotNone(last)
        self.assertGreater(last["inference_ms"], 0.0)


if __name__ == "__main__":
    unittest.main()
