"""Aşama 3 testleri: otomatik kalibrasyon, tek tık onay/düzeltme ve kamera kayma izleyici."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from app.vision import AutoCalibrator, CameraShiftMonitor, VisionConfigStore


def _make_store_scene(seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    # Zengin dokulu arka plan (ORB anahtar noktaları gerçek mağaza sahnesini taklit etsin)
    scene = rng.integers(55, 110, size=(360, 640, 3), dtype=np.uint8)
    # Sol tarafta dokulu raf kutuları
    for r in range(50, 210, 44):
        for c in range(30, 300, 56):
            color = tuple(int(v) for v in rng.integers(140, 245, size=3))
            scene[r : r + 32, c : c + 38] = color
    # Sağ tarafta aydınlık kapı açıklığı ve koyu dikey kasa çizgileri
    scene[28:325, 500:615] = (232, 235, 238)
    scene[28:325, 495:502] = (12, 12, 12)
    scene[28:325, 613:620] = (12, 12, 12)
    # Orta kuşakta yatay kasa tezgahı
    scene[190:245, 220:390] = (195, 175, 145)
    scene[188:194, 220:390] = (25, 25, 25)
    return scene


class VisionStage3Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="gallus_vision_s3_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_auto_calibration_propose_one_click_approve_and_override(self) -> None:
        scene = _make_store_scene()
        cal = AutoCalibrator()
        store = VisionConfigStore(self.tmpdir, retention_days=3)

        proposal = cal.propose_from_frame(scene, camera_id="cam_main", track_points=[(0.82, 0.70), (0.79, 0.75)])
        self.assertEqual(proposal.status, "proposed")
        self.assertGreaterEqual(len(proposal.shelf_zones), 1)
        self.assertGreaterEqual(proposal.confidence, 0.65)
        self.assertGreater(proposal.entry_line["p1"][0], 0.5)

        # Tek tıkla onay ve paylaşımlı depoya kayıt
        approved = cal.approve(proposal, config_store=store, approved_by="Kasiyer Ayşe")
        self.assertEqual(approved.status, "approved")
        self.assertEqual(approved.approved_by, "Kasiyer Ayşe")
        self.assertIsNotNone(approved.approved_at)

        saved_cam = store.get_camera("cam_main")
        self.assertIsNotNone(saved_cam)
        self.assertEqual(saved_cam.zones["calibration_status"], "approved")
        self.assertEqual(saved_cam.entry_line["p1"], approved.entry_line["p1"])

        # Kasiyer düzeltmesi (override)
        overridden = cal.approve(
            approved,
            config_store=store,
            approved_by="Patron",
            overrides={
                "entry_line": {"p1": [0.72, 0.10], "p2": [0.72, 0.90], "inside_side": "left"},
                "cashier_zone": {"id": "kasa", "name": "Kasa", "x": 0.30, "y": 0.45, "w": 0.25, "h": 0.25},
            },
        )
        self.assertEqual(overridden.entry_line["p1"], [0.72, 0.1])
        self.assertAlmostEqual(overridden.to_entry_line().p1[0], 0.72, places=3)
        self.assertEqual(store.get_camera("cam_main").zones["cashier_zone"]["x"], 0.3)

    def test_camera_shift_monitor_detects_shift_and_ignores_transient_occlusion(self) -> None:
        scene = _make_store_scene(seed=19)
        cal = AutoCalibrator()
        monitor = CameraShiftMonitor(shift_threshold_px=12.0, min_inlier_ratio=0.28, sustained_frames=3)
        monitor.set_reference(scene)

        # 1) Sabit kare -> yanlış alarm yok
        for _ in range(4):
            r = monitor.check_frame(scene, calibrator=cal, camera_id="cam_main")
            self.assertFalse(r["shifted"])

        # 2) Tek karelik kısmi engel (kişi geçişi simülasyonu) -> yanlış alarm yok
        occluded = scene.copy()
        occluded[40:340, 120:260] = (30, 30, 30)
        r_occ = monitor.check_frame(occluded, calibrator=cal, camera_id="cam_main")
        self.assertFalse(r_occ["shifted"])
        # Sonraki normal kare streak'i sıfırlamalı
        r_back = monitor.check_frame(scene, calibrator=cal, camera_id="cam_main")
        self.assertFalse(r_back["shifted"])
        self.assertEqual(r_back["streak"], 0)

        # 3) Gerçek kamera kayması (60 px yatay = 320x180 ölçeğinde ~30 px) -> 3 ardışık karede onaylı uyarı
        shifted_scene = np.roll(scene, shift=60, axis=1)
        r1 = monitor.check_frame(shifted_scene, calibrator=cal, camera_id="cam_main")
        r2 = monitor.check_frame(shifted_scene, calibrator=cal, camera_id="cam_main")
        r3 = monitor.check_frame(shifted_scene, calibrator=cal, camera_id="cam_main")
        self.assertFalse(r1["shifted"])
        self.assertFalse(r2["shifted"])
        self.assertTrue(r3["shifted"])
        self.assertIsNotNone(r3["suggested_proposal"])
        self.assertEqual(r3["suggested_proposal"]["status"], "recalibration_required")


if __name__ == "__main__":
    unittest.main()
