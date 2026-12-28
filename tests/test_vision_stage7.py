"""Aşama 7 testleri: YuNet + SFace yüz tanıma, tek anahtarlı açık rıza geçidi ve kalıcı silme."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from app.vision import CustomerFaceVault, FaceRecognitionEngine, ensure_face_models


class VisionStage7Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="gallus_vision_s7_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_face_vault_test_mode_vs_live_consent_and_permanent_delete(self) -> None:
        rng = np.random.default_rng(42)
        emb_a = rng.normal(size=128).astype(np.float32)
        emb_a_same = emb_a + rng.normal(scale=0.05, size=128).astype(np.float32)
        emb_unknown = -emb_a

        # Test modu: require_explicit_consent=False
        vault = CustomerFaceVault(self.tmpdir, require_explicit_consent=False, similarity_threshold=0.40)
        res_test = vault.enroll_embedding(
            customer_id="cust_1",
            display_name="Test Müşteri",
            embedding=emb_a,
            consent_given=False,
        )
        self.assertTrue(res_test["ok"])

        hit = vault.match_embedding(emb_a_same)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["customer_id"], "cust_1")

        # Tanınmayan yüz eşleşmez ve kasaya kaydedilmez
        miss = vault.match_embedding(emb_unknown)
        self.assertIsNone(miss)
        self.assertEqual(len(vault.list_profiles()), 1)

        # Yayın modu: tek anahtarla açık rıza zorunlu yapılır
        vault.set_require_explicit_consent(True)
        blocked = vault.enroll_embedding(
            customer_id="cust_2",
            display_name="Rızasız",
            embedding=emb_unknown,
            consent_given=False,
        )
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked.get("consent_required"))
        self.assertEqual(len(vault.list_profiles()), 1)

        allowed = vault.enroll_embedding(
            customer_id="cust_2",
            display_name="Rızalı Müşteri",
            embedding=emb_unknown,
            consent_given=True,
        )
        self.assertTrue(allowed["ok"])
        self.assertEqual(len(vault.list_profiles()), 2)

        # Rıza geri çekme -> kalıcı silme
        self.assertTrue(vault.revoke_and_delete("cust_1"))
        self.assertIsNone(vault.match_embedding(emb_a_same))
        # Diskten yeniden yüklendiğinde de silinmiş olmalı
        reloaded = CustomerFaceVault(self.tmpdir, require_explicit_consent=True)
        self.assertEqual([p["customer_id"] for p in reloaded.list_profiles()], ["cust_2"])

    def test_named_staff_guest_and_drift_guarded_auto_enrich(self) -> None:
        rng = np.random.default_rng(7)
        anchor = rng.normal(size=128).astype(np.float32)
        anchor = anchor / np.linalg.norm(anchor)

        vault = CustomerFaceVault(
            self.tmpdir,
            require_explicit_consent=True,  # Yayın modunda bile çalışan ve misafir engellenmemeli
            similarity_threshold=0.40,
            max_poses_per_customer=4,
            auto_enrich_enabled=True,
            auto_enrich_min_sim=0.60,
            auto_enrich_max_dup_sim=0.92,
            auto_enrich_cooldown_sec=5.0,
        )
        # Birdal (sahip/çalışan) ve sohbet misafiri kaydı
        r_owner = vault.enroll_staff_embedding(
            staff_id="staff_birdal",
            display_name="Birdal",
            embedding=anchor,
            role="sahip",
            photo_rel="staff_thumbs/face_staff_birdal.jpg",
        )
        self.assertTrue(r_owner["ok"])
        self.assertEqual(r_owner["photo_rel"], "staff_thumbs/face_staff_birdal.jpg")

        guest_vec = -anchor
        r_guest = vault.enroll_embedding(
            customer_id="guest_ali",
            display_name="Ali (Sohbet)",
            embedding=guest_vec,
            profile_type="guest",
            role="misafir",
        )
        self.assertTrue(r_guest["ok"])
        self.assertEqual(r_guest["profile_type"], "guest")

        # Çok benzer kopya (dup >= 0.92) eklenmemeli
        near_dup = anchor + rng.normal(scale=0.01, size=128).astype(np.float32)
        self.assertFalse(vault.maybe_auto_enrich("staff_birdal", near_dup, similarity=0.99, now_ts=100.0))
        # Düşük güvenli eşleşme (sim < 0.60) eklenmemeli (kimlik kaymasını önler)
        self.assertFalse(vault.maybe_auto_enrich("staff_birdal", anchor, similarity=0.45, now_ts=100.0))

        # Geçerli yeni açılar eklenmeli ve anchor poz (index 0) ASLA silinmemeli
        for i in range(6):
            noise = rng.normal(scale=0.07, size=128).astype(np.float32)
            cand = anchor + noise
            cand = cand / np.linalg.norm(cand)
            sim = float(np.dot(anchor, cand))
            self.assertGreater(sim, 0.60)
            self.assertLess(sim, 0.92)
            ok_e = vault.maybe_auto_enrich("staff_birdal", cand, similarity=sim, now_ts=100.0 + i * 10.0)
            self.assertTrue(ok_e)

        stored = vault._profiles["staff_birdal"]
        self.assertEqual(len(stored["embeddings"]), 4)
        self.assertEqual(stored["auto_enriched_count"], 6)
        anchor_saved = np.asarray(stored["embeddings"][0], dtype=np.float32)
        self.assertGreater(float(np.dot(anchor_saved, anchor)), 0.999)

    def test_yunet_sface_models_load_and_run(self) -> None:
        yunet, sface = ensure_face_models()
        self.assertTrue(yunet.is_file())
        self.assertTrue(sface.is_file())
        vault = CustomerFaceVault(self.tmpdir, require_explicit_consent=False)
        engine = FaceRecognitionEngine(vault=vault)
        blank = np.full((360, 640, 3), 100, dtype=np.uint8)
        res = engine.identify_frame(blank)
        self.assertEqual(res["faces_detected"], 0)
        self.assertEqual(res["unmatched_discarded"], 0)
        self.assertGreater(res["inference_ms"], 0.0)


if __name__ == "__main__":
    unittest.main()
