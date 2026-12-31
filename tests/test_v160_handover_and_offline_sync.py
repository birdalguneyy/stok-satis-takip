import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.database.cloud_db import CloudDatabase
from app.database.connection import Database
from app.database.migrations import run_migrations
from app.services.tapo_camera_service import TapoGuardianEngine
from app.vision.cv_enhancements import (
    BagHandoverDetector,
    KalmanCentroidSmoother,
    probe_installed_cv_libraries,
)


class TestV160CVEnhancements(unittest.TestCase):
    def test_probe_libraries_and_kalman_smoother(self):
        info = probe_installed_cv_libraries()
        self.assertIn("available", info)
        self.assertIn("versions", info)

        smoother = KalmanCentroidSmoother()
        # Noisy oscillating measurements around x=100, y=200 should smooth cleanly
        xs = [100.0, 118.0, 84.0, 112.0, 90.0, 106.0]
        smoothed = [smoother.smooth(1, x, 200.0)[0] for x in xs]
        self.assertEqual(len(smoothed), len(xs))
        self.assertLess(abs(smoothed[-1] - 100.0), 15.0)
        smoother.drop(1)

    def test_bag_handover_detector_emits_once_per_new_store_bag(self):
        det = BagHandoverDetector()
        # Customer enters WITHOUT a bag
        det.record_entry_bag_state(7, False)
        # First frame without bag -> no handover
        self.assertIsNone(
            det.evaluate(track_id=7, bbox=(300, 150, 380, 420), bags=[], frame_shape=(720, 1280), now_epoch=100.0)
        )
        # Customer near staff receives a bag -> handover emitted!
        hv = det.evaluate(
            track_id=7,
            bbox=(300, 150, 380, 420),
            bags=[{"bbox": [330, 310, 370, 380], "confidence": 0.72, "label": "plastic_bag"}],
            staff_bboxes=[(250, 145, 320, 415)],
            frame_shape=(720, 1280),
            now_epoch=112.0,
            customer_label="Müşteri #7",
        )
        self.assertIsNotNone(hv)
        self.assertTrue(hv["near_staff"])
        self.assertGreater(hv["confidence"], 0.80)
        # Subsequent frames for same track do NOT duplicate handover
        self.assertIsNone(
            det.evaluate(
                track_id=7,
                bbox=(305, 150, 385, 420),
                bags=[{"bbox": [335, 310, 375, 380], "confidence": 0.75, "label": "plastic_bag"}],
                frame_shape=(720, 1280),
                now_epoch=114.0,
            )
        )

        # Customer who entered WITH a bag does NOT trigger store handover
        det.record_entry_bag_state(9, True)
        self.assertIsNone(
            det.evaluate(
                track_id=9,
                bbox=(300, 150, 380, 420),
                bags=[{"bbox": [330, 310, 370, 380], "confidence": 0.80, "label": "handbag"}],
                frame_shape=(720, 1280),
                now_epoch=120.0,
            )
        )


class TestV160DelayedReceiptHandover(unittest.TestCase):
    def test_post_exit_late_receipt_matches_bag_handover_moment_not_cut_time(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            eng = TapoGuardianEngine(storage_dir=root, desktop_recording=False)
            day_dir = root / "2026-12-31"
            day_dir.mkdir(parents=True, exist_ok=True)
            clip_rel = "2026-12-31/cont_140000_handover.webm"
            (root / clip_rel).write_bytes(b"\x1a\x45\xdf\xa3" + b"0" * 1024)
            snap_hv = "2026-12-31/poset_teslim_140100.jpg"
            (root / snap_hv).write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 200)

            base_ep = 1798714800.0
            eng._continuous_segments.append({
                "id": "seg_hv",
                "date": "2026-12-31",
                "clip_rel": clip_rel,
                "started_at": "2026-12-31 14:00:00",
                "ended_at": "2026-12-31 14:15:00",
                "start_epoch": base_ep,
                "end_epoch": base_ep + 900.0,
                "minutes": {},
            })

            # 1) Customer receives bag at +60s (offset_sec=60)
            eng._events.append({
                "id": "hv_1",
                "kind": "bag_handover",
                "occurred_at": "2026-12-31 14:01:00",
                "epoch": base_ep + 60.0,
                "track_id": 42,
                "customer_label": "Müşteri #42",
                "receipt_cut": False,
                "snapshot_rel": snap_hv,
                "clip_rel": clip_rel,
                "clip_offset_sec": 60,
                "status": "bag_handed_over",
                "summary": "🛍️ Poşet Teslim Edildi (Müşteri #42)",
            })
            # 2) Customer exits at +95s (unreceipted yet)
            eng._events.append({
                "id": "exit_1",
                "kind": "customer_exit",
                "occurred_at": "2026-12-31 14:01:35",
                "epoch": base_ep + 95.0,
                "track_id": 42,
                "customer_label": "Müşteri #42",
                "carrying_bag": True,
                "bag_handover_snapshot_rel": snap_hv,
                "bag_handover_clip_rel": clip_rel,
                "bag_handover_offset_sec": 60,
                "bag_handover_epoch": base_ep + 60.0,
                "bag_handover_at": "2026-12-31 14:01:00",
                "receipt_cut": False,
                "clip_rel": clip_rel,
                "clip_offset_sec": 95,
                "status": "customer_exited_unpaid",
                "summary": "🚪 Müşteri Çıkışı (Müşteri #42) — ⚠️ Fiş kesilmedi",
            })

            # 3) Receipt is cut 3 minutes AFTER exit (+275s)!
            eng.notify_sale(
                sale_id=505,
                receipt_no="3112505",
                customer_name="Mağaza Müşterisi",
                total_amount=220.0,
                sold_at="2026-12-31 14:04:35",
                now_epoch=base_ep + 275.0,
            )

            # Exit event must be retroactively flipped to paid
            exit_ev = next(e for e in eng._events if e["id"] == "exit_1")
            self.assertTrue(exit_ev["receipt_cut"])
            self.assertEqual(exit_ev["status"], "customer_exited_paid")

            # Evidence lookup MUST return bag handover moment (60 - 4 = 56s), NOT 275s receipt cut time!
            ev_res = eng.find_sale_evidence(sale_id="505")
            self.assertTrue(ev_res["matched"])
            self.assertEqual(ev_res["moment_type"], "bag_handover")
            self.assertEqual(ev_res["snapshot_rel"], snap_hv)
            self.assertEqual(ev_res["start_sec"], 56)


class TestV160OfflineFirebaseAutoSync(unittest.TestCase):
    def test_offline_sale_and_cash_movement_sync_when_firebase_returns(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database.reset_instance(Path(td) / "offline_sync.db")
            run_migrations(db)
            cdb = CloudDatabase()
            cdb.db = db
            cdb.firestore_db = None

            with db.get_connection() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO users (id, company_name, full_name, phone, email, password_hash, role, synced_to_cloud) "
                    "VALUES (1, 'Gallus', 'Patron', '5550000011', 'p@test.local', 'h', 'patron', 1)"
                )
                conn.execute(
                    "INSERT OR IGNORE INTO categories (id, name, user_id, synced_to_cloud) VALUES (1, 'Mama', 1, 1)"
                )

            # Offline sale + brand-new offline cash movement (edited_at IS NULL!)
            with mock.patch.object(cdb, "ensure_firebase", return_value=False):
                ok_sale, _ = cdb.add_sale(
                    cart_items=[{"product_id": 1, "product_name": "Kedi Maması", "barcode": "123", "unit_price": 150.0, "quantity": 1, "unit": "adet"}],
                    payment_method="nakit",
                    user_id=1,
                )[:2]
                self.assertTrue(ok_sale)
                ok_mov, _, _ = cdb.add_cash_movement(
                    movement_type="kasa_cikis",
                    amount=50.0,
                    description="Bozuk para alımı",
                    user_id=1,
                )
                self.assertTrue(ok_mov)

            pend_before = cdb.get_pending_cloud_sync_counts(user_id=1)
            self.assertGreaterEqual(pend_before["sales"], 1)
            self.assertGreaterEqual(pend_before["cash_movements"], 1)
            self.assertGreaterEqual(pend_before["total_pending"], 2)

            # Simulate Firebase coming back online
            pushed_docs = []

            class FakeDoc:
                def __init__(self, col, doc_id):
                    self.col = col
                    self.doc_id = doc_id

                def set(self, payload, **kwargs):
                    pushed_docs.append((self.col, self.doc_id))

            class FakeCol:
                def __init__(self, col):
                    self.col = col

                def document(self, doc_id):
                    return FakeDoc(self.col, doc_id)

            class FakeFirestore:
                def collection(self, col):
                    return FakeCol(col)

            cdb.firestore_db = FakeFirestore()
            with mock.patch.object(cdb, "ensure_firebase", return_value=True):
                res = cdb.sync_offline_data_with_firebase(user_id=1, allow_pull=False)

            self.assertTrue(res["synced"])
            cols = {c for c, _ in pushed_docs}
            self.assertIn("sales", cols)
            self.assertIn("cash_movements", cols)

            pend_after = cdb.get_pending_cloud_sync_counts(user_id=1)
            self.assertEqual(pend_after["sales"], 0)
            self.assertEqual(pend_after["cash_movements"], 0)


if __name__ == "__main__":
    unittest.main()
