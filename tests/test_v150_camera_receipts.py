import tempfile
import unittest
from pathlib import Path

import numpy as np

from app.services import printer_service
from app.services.tapo_camera_service import TapoGuardianEngine
from app.services.vision_pipeline import (
    AutoStaffLearner,
    PersonAndBagTracker,
    StaffReIDBank,
    TrackedPerson,
)


class TestV150BroomAndCounting(unittest.TestCase):
    def test_live_tracker_ignores_hand_foot_oscillation_false_cleaning(self):
        with tempfile.TemporaryDirectory() as td:
            bank = StaffReIDBank(Path(td) / "staff.json")
            tracker = PersonAndBagTracker(staff_bank=bank)
            import cv2
            frame = np.full((240, 320, 3), 210, dtype=np.uint8)
            fg = np.zeros((240, 320), dtype=np.uint8)
            cv2.rectangle(fg, (110, 60), (160, 200), 255, -1)
            tr = TrackedPerson(
                track_id=1,
                box=(110, 60, 50, 140),
                centroid=(135.0, 130.0),
                prev_centroid=(135.0, 130.0),
                first_seen_epoch=1.0,
                last_seen_epoch=1.0,
                lower_motion_xs=[115.0, 155.0, 118.0, 158.0, 116.0, 154.0],
                mid_motion_xs=[112.0, 152.0, 114.0, 150.0, 113.0, 151.0],
            )
            for step in range(10):
                tracker._update_track(tr, (110, 60, 50, 140), frame, fg, [], None, 1.0 + step * 0.2, "2026-12-31 12:00:00")
            self.assertFalse(tr.holding_broom)
            self.assertEqual(tr.broom_frames, 0)

    def test_door_line_hysteresis_prevents_flicker_flip(self):
        with tempfile.TemporaryDirectory() as td:
            bank = StaffReIDBank(Path(td) / "staff.json")
            tracker = PersonAndBagTracker(staff_bank=bank, door_line_x_norm=0.50, outside_side="right")
            # Frame width 100 -> line at 50, hysteresis band +-4 (46..54)
            self.assertEqual(tracker._side_of_door(40.0, 100, prev_side=None), "inside")
            # Small jitter just past 50 should STAY inside
            self.assertEqual(tracker._side_of_door(52.0, 100, prev_side="inside"), "inside")
            # Clear step past band crosses to outside
            self.assertEqual(tracker._side_of_door(56.0, 100, prev_side="inside"), "outside")
            # Small jitter back inside band should STAY outside
            self.assertEqual(tracker._side_of_door(48.0, 100, prev_side="outside"), "outside")


class TestV150AutoStaffAndRecordings(unittest.TestCase):
    def test_auto_staff_learner_promotes_recurring_person_and_renames(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bank = StaffReIDBank(root / "staff.json")
            learner = AutoStaffLearner(
                root / "auto_staff.json",
                min_dwell_to_observe_sec=5.0,
                promote_dwell_sec=30.0,
                promote_sessions=2,
                single_session_promote_sec=999.0,
            )
            emb = np.zeros(16, dtype=np.float32)
            emb[0] = 0.8
            emb[3] = 0.6

            # Session 1: 18s inside
            tr1 = TrackedPerson(
                track_id=10, box=(10, 10, 40, 90), centroid=(30.0, 55.0), prev_centroid=(30.0, 55.0),
                first_seen_epoch=100.0, last_seen_epoch=118.0, dwell_seconds=18.0, embedding=emb,
            )
            res1 = learner.observe_track(tr1, now_epoch=118.0, timestamp_str="2026-12-31 10:00:18", staff_bank=bank)
            self.assertIsNone(res1)

            # Session 2: 20s inside (total 38s, 2 sessions -> auto-promoted!)
            tr2 = TrackedPerson(
                track_id=20, box=(12, 12, 40, 90), centroid=(32.0, 57.0), prev_centroid=(32.0, 57.0),
                first_seen_epoch=200.0, last_seen_epoch=220.0, dwell_seconds=20.0, embedding=emb,
            )
            res2 = learner.observe_track(tr2, now_epoch=220.0, timestamp_str="2026-12-31 11:00:20", staff_bank=bank)
            self.assertIsNotNone(res2)
            self.assertTrue(tr2.is_staff)
            self.assertTrue(bank.list_public()[0]["auto_learned"])

            renamed = bank.rename(res2["id"], "Emirhan")
            self.assertEqual(renamed["name"], "Emirhan")
            self.assertFalse(renamed["auto_learned"])

    def test_activity_timeline_continuous_index_and_sale_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            eng = TapoGuardianEngine(storage_dir=root, desktop_recording=False)
            day_dir = root / "2026-12-31"
            day_dir.mkdir(parents=True, exist_ok=True)
            fake_vid = day_dir / "cont_140000_abc123.webm"
            fake_vid.write_bytes(b"\x1a\x45\xdf\xa3" + b"0" * 1024)

            seg = {
                "id": "seg1",
                "date": "2026-12-31",
                "clip_rel": "2026-12-31/cont_140000_abc123.webm",
                "started_at": "2026-12-31 14:00:00",
                "ended_at": "2026-12-31 14:15:00",
                "start_epoch": 1798714800.0,
                "end_epoch": 1798715700.0,
                "minutes": {},
            }
            eng._active_segment = seg
            eng._continuous_segments.append(seg)
            eng._record_segment_minute(1798714925.0, "2026-12-31 14:02:05", motion_score=1.0, event_tag="entry")
            eng._record_segment_minute(1798715100.0, "2026-12-31 14:05:00", motion_score=0.9, event_tag="sale")

            eng._events.extend([
                {
                    "id": "e1", "kind": "customer_entry", "occurred_at": "2026-12-31 14:02:05",
                    "epoch": 1798714925.0, "clip_rel": seg["clip_rel"], "clip_offset_sec": 125, "summary": "Giriş",
                },
                {
                    "id": "e2", "kind": "shelf_pickup", "occurred_at": "2026-12-31 14:03:10",
                    "epoch": 1798714990.0, "clip_rel": seg["clip_rel"], "clip_offset_sec": 190, "summary": "Raf",
                },
                {
                    "id": "e3", "kind": "customer_exit", "occurred_at": "2026-12-31 14:05:30",
                    "epoch": 1798715130.0, "receipt_cut": False, "clip_rel": seg["clip_rel"], "clip_offset_sec": 330, "summary": "Çıkış",
                },
                {
                    "id": "s1", "kind": "sale_tagged", "linked_sale_id": "77", "receipt_no": "311277",
                    "occurred_at": "2026-12-31 14:05:00", "epoch": 1798715100.0,
                    "clip_rel": seg["clip_rel"], "clip_offset_sec": 300, "summary": "Satış",
                },
            ])

            act = eng.get_activity_timeline(date_filter="2026-12-31", kind="all")
            self.assertEqual(act["summary"]["entries"], 1)
            self.assertEqual(act["summary"]["exits"], 1)
            self.assertEqual(act["summary"]["shelves"], 1)
            self.assertEqual(act["summary"]["unpaid"], 1)
            self.assertEqual(act["hours"][0]["hour"], "14:00")

            recs = eng.list_continuous_recordings(date_filter="2026-12-31")
            self.assertEqual(len(recs["segments"]), 1)
            self.assertEqual(len(recs["segments"][0]["motion_minutes"]), 2)
            self.assertEqual(recs["segments"][0]["motion_minutes"][0]["minute"], "14:02")

            ev_sale = eng.find_sale_evidence(sale_id="77")
            self.assertTrue(ev_sale["matched"])
            self.assertEqual(ev_sale["start_sec"], 295)
            self.assertEqual(ev_sale["clip_rel"], seg["clip_rel"])

            # Timestamp fallback into continuous segment
            ev_fb = eng.find_sale_evidence(sale_id="999", sold_at="2026-12-31 14:04:00")
            self.assertTrue(ev_fb["matched"])
            self.assertEqual(ev_fb["source"], "continuous_segment")
            self.assertGreaterEqual(ev_fb["start_sec"], 200)


class TestV150CompactReceipts(unittest.TestCase):
    def test_fast_escpos_compact_single_line_and_tight_spacing(self):
        sale = {
            "sale_id": 101,
            "receipt_no": "311201",
            "sold_at": "2026-12-31 14:05:00",
            "channel": "magaza",
            "payment_method": "nakit",
            "total_amount": 350.0,
            "items": [
                {"product_name": "Tavuklu Kedi Maması", "quantity": 1, "unit": "adet", "unit_price": 200.0, "subtotal": 200.0},
                {"product_name": "Yumurta 30lu", "quantity": 1, "unit": "koli", "unit_price": 150.0, "subtotal": 150.0},
            ],
        }
        data = printer_service.build_fast_escpos_sale_bytes(sale, store_name="GALLUS MAMA", paper_width_mm=80, auto_cut=True)
        # Compact line spacing ESC 3 0x14 (20 dots)
        self.assertIn(b"\x1b3\x14", data)
        # Single-line item format ("1x ...")
        self.assertIn(b"1x Tavuklu Kedi Mamasi", data)
        self.assertIn(b"1x Yumurta 30lu", data)
        self.assertNotIn(b"SIPARIS BILGI FISI (MALI DEGERI YOKTUR)", data)
        self.assertLess(len(data), 520)

    def test_raster_receipt_image_is_compact(self):
        sale = {
            "sale_id": 102,
            "receipt_no": "311202",
            "sold_at": "2026-12-31 14:10:00",
            "channel": "magaza",
            "payment_method": "kart",
            "total_amount": 250.0,
            "items": [
                {"product_name": "Kedi Maması 15kg", "quantity": 1, "unit": "çuval", "unit_price": 250.0, "subtotal": 250.0},
            ],
        }
        img = printer_service.render_receipt_image(sale, store_name="GALLUS MAMA", paper_width_mm=80)
        # Compact 1-item 80mm receipt stays very short (< 300px height at 203 DPI ~ 37mm!)
        self.assertLess(img.size[1], 300)


if __name__ == "__main__":
    unittest.main()
