"""Aşama 2 testleri: YOLO11 + ByteTrack müşteri sayma, jitter koruması ve passerby ayrımı."""

from __future__ import annotations

import unittest

import numpy as np

from app.vision import EntryLine, LineCrossingCounter, YoloByteTrackPeopleCounter


def _bbox_at_x(x_norm: float, w: int = 640, h: int = 360) -> tuple[int, int, int, int]:
    cx = int(x_norm * w)
    return (max(0, cx - 20), int(0.30 * h), min(w - 1, cx + 20), int(0.88 * h))


class VisionStage2Tests(unittest.TestCase):
    def test_line_crossing_entries_exits_jitter_and_passerby(self) -> None:
        counter = LineCrossingCounter(
            EntryLine(p1=(0.66, 0.08), p2=(0.66, 0.92), inside_side="left", deadband_norm=0.015),
            min_side_frames=2,
            max_track_age_sec=3.0,
        )
        shape = (360, 640, 3)

        # t=0..1: Track 1 ve Track 2 dışarıda, Track 3 çizgi üzerinde jitter, Track 4 yalnızca dışarıda
        counter.update(
            [
                (1, _bbox_at_x(0.80), 0.9),
                (2, _bbox_at_x(0.85), 0.9),
                (3, _bbox_at_x(0.80), 0.9),
                (4, _bbox_at_x(0.90), 0.9),
            ],
            shape,
            now_ts=1.0,
        )
        # Track 1 ve 2 içeri girer; Track 3 deadband'de ve kısa taşma yapar (geri dışarı döner)
        counter.update(
            [
                (1, _bbox_at_x(0.55), 0.9),
                (2, _bbox_at_x(0.50), 0.9),
                (3, _bbox_at_x(0.655), 0.9),  # deadband içi
                (4, _bbox_at_x(0.88), 0.9),
            ],
            shape,
            now_ts=1.5,
        )
        counter.update(
            [
                (1, _bbox_at_x(0.52), 0.9),
                (2, _bbox_at_x(0.48), 0.9),
                (3, _bbox_at_x(0.63), 0.9),  # tek karelik taşma
                (4, _bbox_at_x(0.92), 0.9),
            ],
            shape,
            now_ts=2.0,
        )
        # Track 3 tekrar dışarı döner (sayılmamalı!)
        counter.update(
            [
                (1, _bbox_at_x(0.50), 0.9),
                (2, _bbox_at_x(0.45), 0.9),
                (3, _bbox_at_x(0.75), 0.9),
            ],
            shape,
            now_ts=2.5,
        )
        # Track 1 çıkış yapar (2 kare onay)
        counter.update([(1, _bbox_at_x(0.78), 0.9), (2, _bbox_at_x(0.45), 0.9)], shape, now_ts=3.0)
        res = counter.update([(1, _bbox_at_x(0.82), 0.9), (2, _bbox_at_x(0.45), 0.9)], shape, now_ts=3.5)

        # t=6.0: Track 4 artık max_track_age_sec (3.0s) üstünde -> passerby sayılır
        res = counter.update([(2, _bbox_at_x(0.45), 0.9)], shape, now_ts=6.0)

        self.assertEqual(res["entries"], 2)
        self.assertEqual(res["exits"], 1)
        self.assertEqual(res["current_inside"], 1)
        # Track 3 ve Track 4 ikisi de hiç içeri girmeden kayboldu -> passerby = 2
        self.assertEqual(res["passerbys"], 2)

    def test_yolo_bytetrack_gpu_inference_and_fp32_policy(self) -> None:
        engine = YoloByteTrackPeopleCounter(model_name="yolo11n.pt", imgsz=640)
        if engine.gpu_info["cuda_available"]:
            self.assertEqual(engine.device, "cuda:0")
            self.assertFalse(engine.use_fp16, "GTX 1070 Pascal SM 6.1 FP32 kullanmalıdır.")

        frame = np.full((360, 640, 3), 80, dtype=np.uint8)
        last = None
        for i in range(5):
            last = engine.process_frame(frame, now_ts=10.0 + i * 0.1)
        self.assertIsNotNone(last)
        self.assertGreater(last["inference_ms"], 0.0)
        self.assertIn("entries", last)
        self.assertIn("current_inside", last)


if __name__ == "__main__":
    unittest.main()
