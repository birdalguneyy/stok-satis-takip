"""Aşama 1 testleri: GPU/CUDA 12.6, makine DPAPI, çoklu kamera akışı ve 3 günlük şifreli kayıt."""

from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from app.config import TURKEY_TZ
from app.vision import (
    CameraManager,
    CameraSpec,
    EncryptedClipRecorder,
    VisionConfigStore,
    machine_dpapi_seal,
    machine_dpapi_unseal,
    probe_gpu_runtime,
)


class VisionStage1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="gallus_vision_s1_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_gpu_runtime_probe_and_pascal_fp32_policy(self) -> None:
        info = probe_gpu_runtime(run_kernel_check=True)
        self.assertIn("device", info)
        self.assertIn("use_fp16", info)
        if info["torch_installed"] and info["cuda_available"]:
            cap = tuple(info["compute_capability"])
            if cap < (7, 0):
                self.assertFalse(info["use_fp16"], "Pascal SM 6.1 (GTX 1070) FP32 kullanmalıdır.")
            self.assertTrue(info["kernel_check_ok"])
            self.assertIsNotNone(info["kernel_ms"])

    def test_machine_dpapi_roundtrip_and_multicam_config(self) -> None:
        secret = b"gallus-shared-camera-secret-123"
        sealed = machine_dpapi_seal(secret)
        self.assertNotEqual(sealed, secret)
        self.assertEqual(machine_dpapi_unseal(sealed), secret)

        store = VisionConfigStore(self.tmpdir, retention_days=3)
        cam1 = store.upsert_camera(CameraSpec(camera_id="cam_main", name="Ana Kamera", host="192.168.1.2"))
        cam2 = store.upsert_camera(CameraSpec(camera_id="cam_kasa", name="Kasa Üstü", location="Kasa", host="192.168.1.3"))
        store.save_credentials("cam_main", host="192.168.1.2", username="tapo_user", password="secret-value")

        listed = {c.camera_id for c in store.list_cameras()}
        self.assertEqual(listed, {cam1.camera_id, cam2.camera_id})
        raw_json = store.cameras_path.read_text(encoding="utf-8")
        self.assertNotIn("secret-value", raw_json)

        creds = store.load_credentials("cam_main")
        self.assertIsNotNone(creds)
        self.assertEqual(creds["password"], "secret-value")

        self.assertTrue(store.remove_camera("cam_kasa"))
        self.assertEqual([c.camera_id for c in store.list_cameras()], ["cam_main"])

    def test_camera_manager_capture_and_fps(self) -> None:
        idx = [0]

        def make_frame() -> np.ndarray:
            idx[0] += 1
            frame = np.zeros((180, 320, 3), dtype=np.uint8)
            frame[:, :] = (idx[0] % 255, 60, 120)
            return frame

        mgr = CameraManager()
        mgr.add_camera(
            CameraSpec(camera_id="cam_main", name="Test Kamera"),
            source_override=make_frame,
            target_fps=30.0,
            auto_start=True,
        )
        try:
            time.sleep(0.35)
            frame, ts = mgr.get_frame("cam_main")
            self.assertIsNotNone(frame)
            self.assertGreater(ts, 0.0)
            stats = mgr.get_all_stats()["cam_main"]
            self.assertTrue(stats["connected"])
            self.assertGreater(stats["capture_fps"], 0.0)
            self.assertGreaterEqual(stats["frames_read"], 3)
        finally:
            mgr.stop_all()

    def test_encrypted_recorder_aes256_and_3day_retention(self) -> None:
        rec = EncryptedClipRecorder(self.tmpdir, retention_days=3)
        frames = [np.full((120, 160, 3), (i * 20) % 255, dtype=np.uint8) for i in range(6)]
        now = datetime.now(TURKEY_TZ)

        saved = rec.write_encrypted_clip(frames, camera_id="cam_main", fps=10.0, tag="test", timestamp=now)
        enc_path = Path(saved["path"])
        self.assertTrue(enc_path.is_file())

        raw_disk = enc_path.read_bytes()
        self.assertTrue(raw_disk.startswith(b"GMV1"))
        self.assertNotIn(b"ftyp", raw_disk[:64])

        meta, plain_mp4 = rec.decrypt_clip(enc_path)
        self.assertEqual(meta["camera_id"], "cam_main")
        self.assertEqual(meta["frame_count"], 6)
        self.assertIn(b"ftyp", plain_mp4[:64])

        old_dir = rec.clips_dir / (now - timedelta(days=4)).strftime("%Y-%m-%d")
        recent_dir = rec.clips_dir / (now - timedelta(days=1)).strftime("%Y-%m-%d")
        old_dir.mkdir(parents=True, exist_ok=True)
        recent_dir.mkdir(parents=True, exist_ok=True)
        (old_dir / "old.mp4.enc").write_bytes(b"old")
        (recent_dir / "recent.mp4.enc").write_bytes(b"new")

        removed = rec.purge_expired_clips(now=now)
        self.assertGreaterEqual(removed, 1)
        self.assertFalse(old_dir.exists())
        self.assertTrue(recent_dir.exists())


if __name__ == "__main__":
    unittest.main()
