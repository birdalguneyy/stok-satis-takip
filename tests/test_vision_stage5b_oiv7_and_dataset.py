"""Aşama 5B testleri: Open Images V7 yerleşik Plastic bag ve BagDatasetManager."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from app.vision import BagDatasetManager, HybridBagEngine, OIV7_BAG_MODEL


class VisionStage5BTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="gallus_vision_s5b_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_oiv7_model_loads_native_plastic_bag_class_on_gtx1070(self) -> None:
        engine = HybridBagEngine(model_name=OIV7_BAG_MODEL, imgsz=640)
        labels = set(engine.bag_class_map.values())
        self.assertIn("plastic bag", labels, f"OIV7 sınıfları içinde 'plastic bag' bulunamadı: {labels}")
        if engine.gpu_info["cuda_available"]:
            self.assertEqual(engine.device, "cuda:0")
            self.assertFalse(engine.use_fp16, "GTX 1070 Pascal SM 6.1 FP32 kullanmalıdır.")

        frame = np.full((360, 640, 3), 80, dtype=np.uint8)
        res = engine.process_frame(frame, [{"track_id": 1, "bbox": [200, 80, 340, 320]}])
        self.assertGreater(res["inference_ms"], 0.0)

    def test_bag_dataset_manager_approve_reject_and_yolo_export(self) -> None:
        mgr = BagDatasetManager(dataset_dir=self.tmpdir / "bags", models_dir=self.tmpdir / "models", min_required_for_train=2)
        frame = np.full((240, 320, 3), 100, dtype=np.uint8)
        box = [{"bbox": [80, 60, 160, 180], "label": "plastic bag", "confidence": 0.87}]

        c1 = mgr.add_candidate(frame, box, source="auto")
        c2 = mgr.add_candidate(frame, box, source="auto")
        c3 = mgr.add_candidate(frame, box, source="manual")

        self.assertEqual(mgr.get_summary()["pending_count"], 3)
        self.assertIsNotNone(mgr.get_preview_path(c1["candidate_id"]))

        r1 = mgr.review_candidate(c1["candidate_id"], "approve")
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["label_lines"], 1)
        lbl_txt = (mgr.approved_labels_dir / f"{c1['candidate_id']}.txt").read_text(encoding="utf-8").strip()
        self.assertTrue(lbl_txt.startswith("0 "))
        self.assertEqual(len(lbl_txt.split()), 5)

        r2 = mgr.review_candidate(c2["candidate_id"], "approve")
        self.assertTrue(r2["ok"])
        r3 = mgr.review_candidate(c3["candidate_id"], "reject")
        self.assertTrue(r3["ok"])

        summary = mgr.get_summary()
        self.assertEqual(summary["pending_count"], 0)
        self.assertEqual(summary["approved_count"], 2)
        self.assertEqual(summary["rejected_count"], 1)
        self.assertTrue(summary["ready_to_train"])

        yaml_path = mgr.export_yolo_dataset_yaml()
        self.assertTrue(yaml_path.is_file())
        self.assertIn("plastic_bag", yaml_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
