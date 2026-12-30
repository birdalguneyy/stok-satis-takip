import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import numpy as np

from app.config import TURKEY_TZ
from app.database.cloud_db import CloudDatabase
from app.database.connection import Database
from app.database.migrations import run_migrations
from app.services import printer_service
from app.services.vision_pipeline import analyze_cleaning_tool_near_person


class TestV140PrinterService(unittest.TestCase):
    def setUp(self):
        printer_service._RECENT_PRINTED_KEYS.clear()

    def test_fast_escpos_receipt_bytes(self):
        sale = {
            "sale_id": 42,
            "receipt_no": "141201",
            "sold_at": "2026-12-30 14:25:00",
            "channel": "magaza",
            "payment_method": "nakit",
            "customer_name": "Çağlar Şahin",
            "total_amount": 325.5,
            "items": [
                {"product_name": "Köpek Maması (15 kg)", "quantity": 1, "unit": "çuval", "unit_price": 325.5, "subtotal": 325.5},
            ],
        }
        data = printer_service.build_fast_escpos_sale_bytes(sale, store_name="GALLUS MAMA", paper_width_mm=80, auto_cut=True)
        self.assertIsInstance(data, bytes)
        self.assertTrue(data.startswith(b"\x1b@"))
        self.assertIn(b"141201", data)
        self.assertIn(b"Caglar Sahin", data)
        self.assertIn(b"325,50 TL", data)
        self.assertTrue(data.endswith(b"\x1dV\x42\x00"))
        # Lightweight ASCII ESC/POS should stay tiny (< 1 KB vs multi-KB raster bitmaps)
        self.assertLess(len(data), 1024)

    def test_print_sale_receipt_dedupe_and_force_reprint(self):
        sale = {
            "sale_id": 999,
            "receipt_no": "999001",
            "sold_at": "2026-12-30 15:00:00",
            "total_amount": 100.0,
            "items": [{"product_name": "Yumurta", "quantity": 1, "unit": "koli", "unit_price": 100.0, "subtotal": 100.0}],
        }
        with mock.patch.object(printer_service, "is_windows", return_value=True), \
             mock.patch.object(printer_service, "load_printer_settings", return_value={"enabled": True, "fast_escpos": True, "auto_cut": True, "copies": 1, "paper_width_mm": 80, "store_name": "GALLUS"}), \
             mock.patch.object(printer_service, "resolve_printer_name", return_value="POS-80"), \
             mock.patch.object(printer_service, "send_raw_to_printer", return_value=(True, "OK")) as mock_send:
            ok1, _ = printer_service.print_sale_receipt(sale, force=False)
            ok2, msg2 = printer_service.print_sale_receipt(sale, force=False)
            ok3, _ = printer_service.print_sale_receipt(sale, force=True)
            self.assertTrue(ok1)
            self.assertTrue(ok2)
            self.assertTrue(ok3)
            self.assertIn("mükerrer", msg2.lower())
            self.assertEqual(mock_send.call_count, 2)


class TestV140BroomFilter(unittest.TestCase):
    def test_static_shelf_line_not_detected_as_broom_when_walking(self):
        import cv2
        h, w = 240, 320
        bgr = np.full((h, w, 3), 220, dtype=np.uint8)
        fg = np.zeros((h, w), dtype=np.uint8)
        # Person torso/legs blob
        cv2.rectangle(fg, (120, 60), (170, 210), 255, -1)
        # Static background diagonal shelf edge (NOT in fg_mask!)
        cv2.line(bgr, (145, 70), (220, 210), (20, 20, 20), 3)
        res = analyze_cleaning_tool_near_person(
            bgr,
            fg,
            (120, 60, 50, 150),
            lower_motion_xs=[125, 165, 128, 162, 130],
            stationary_person=False,
        )
        self.assertFalse(res["detected"])

    def test_stationary_foreground_broom_with_head_edges_detected(self):
        import cv2
        h, w = 240, 320
        bgr = np.full((h, w, 3), 225, dtype=np.uint8)
        fg = np.zeros((h, w), dtype=np.uint8)
        # Person blob
        cv2.rectangle(fg, (110, 55), (160, 205), 255, -1)
        # Foreground broom handle extending outside leg corridor
        cv2.line(bgr, (150, 95), (218, 202), (35, 35, 35), 4)
        cv2.line(fg, (150, 95), (218, 202), 255, 6)
        # Strong horizontal broom head bristles at floor
        cv2.rectangle(bgr, (200, 198), (242, 209), (30, 30, 30), -1)
        cv2.rectangle(fg, (200, 198), (242, 209), 255, -1)
        res = analyze_cleaning_tool_near_person(
            bgr,
            fg,
            (110, 55, 50, 150),
            lower_motion_xs=[190, 232, 188, 236, 192],
            stationary_person=True,
        )
        self.assertTrue(res["detected"])


class TestV140AltCekmeceVault(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test_v140.db"
        self.db = Database.reset_instance(self.db_path)
        run_migrations(self.db)
        self.cdb = CloudDatabase()
        self.cdb.db = self.db
        self._sync_patch = mock.patch.object(self.cdb, "_sync_doc_to_cloud", return_value=None)
        self._sync_patch.start()
        self.uid = 1
        with self.db.get_connection() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO users (id, company_name, full_name, phone, email, password_hash, role) "
                "VALUES (1, 'Gallus', 'Patron', '5550000001', 'patron@test.local', 'x', 'patron')"
            )
        self.bdate = datetime.now(TURKEY_TZ).strftime("%Y-%m-%d")

    def tearDown(self):
        self._sync_patch.stop()
        self.tmp.cleanup()

    def test_persistent_vault_and_patron_alt_cekmece_isolation(self):
        actor = {"name": "Patron", "role": "patron", "user_id": self.uid}
        ok_open, _, _ = self.cdb.open_cash_day(
            opening_amount=2000.0,
            business_date=self.bdate,
            user_id=self.uid,
            actor=actor,
        )
        self.assertTrue(ok_open)

        # Transfer 1200 TL whole bills to lower drawer -> vault becomes 1200, upper expected_cash becomes 800
        ok_tf, _, _ = self.cdb.transfer_upper_to_lower_drawer(
            transfer_amount=1200.0,
            remaining_upper_cash=800.0,
            business_date=self.bdate,
            user_id=self.uid,
            actor=actor,
        )
        self.assertTrue(ok_tf)
        s1 = self.cdb.get_cash_summary(business_date=self.bdate, user_id=self.uid)
        self.assertAlmostEqual(s1["lower_drawer_vault_balance"], 1200.0, places=2)
        self.assertAlmostEqual(s1["expected_cash"], 800.0, places=2)

        # Patron withdraws 500 TL from ALT ÇEKMECE -> vault becomes 700, upper expected_cash STAYS 800!
        ok_m, _, mov = self.cdb.add_cash_movement(
            movement_type="kasa_cikis",
            category="patron_alt_cekmece",
            amount=500.0,
            description="Patron alt çekmeceden nakit aldı",
            movement_date=f"{self.bdate} 15:00:00",
            user_id=self.uid,
            actor=actor,
        )
        self.assertTrue(ok_m)
        self.assertAlmostEqual(mov["lower_drawer_vault_balance"], 700.0, places=2)

        s2 = self.cdb.get_cash_summary(business_date=self.bdate, user_id=self.uid)
        self.assertAlmostEqual(s2["lower_drawer_vault_balance"], 700.0, places=2)
        self.assertAlmostEqual(s2["lower_drawer_patron_withdrawals"], 500.0, places=2)
        self.assertAlmostEqual(s2["expected_cash"], 800.0, places=2)

        # Set/calibrate vault balance directly
        v = self.cdb.set_lower_drawer_vault_balance(950.0, reason="Sayım kalibrasyonu", actor=actor, user_id=self.uid)
        self.assertAlmostEqual(v["balance"], 950.0, places=2)
        self.assertAlmostEqual(self.cdb.get_lower_drawer_vault(user_id=self.uid)["balance"], 950.0, places=2)

    def test_periodic_cash_check_alert_after_120_min(self):
        now_tr = datetime(2026, 12, 30, 14, 0, 0, tzinfo=TURKEY_TZ)
        old_open = (now_tr - timedelta(minutes=135)).strftime("%Y-%m-%d %H:%M:%S")
        day = {
            "status": "open",
            "business_date": "2026-12-30",
            "opened_at": old_open,
        }
        alert = self.cdb.build_upper_drawer_alert(
            day,
            current_upper_cash=250.0,
            limit_tl=600.0,
            now_tr=now_tr,
        )
        self.assertFalse(alert["exceeded"])
        self.assertTrue(alert["periodic_check_due"])
        self.assertTrue(alert["should_prompt"])
        self.assertIn("alt çekmeceye", alert["message"].lower())

        recent_open = (now_tr - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        day_recent = {**day, "opened_at": recent_open}
        alert_recent = self.cdb.build_upper_drawer_alert(
            day_recent,
            current_upper_cash=250.0,
            limit_tl=600.0,
            now_tr=now_tr,
        )
        self.assertFalse(alert_recent["periodic_check_due"])
        self.assertFalse(alert_recent["should_prompt"])

    def test_web_lower_drawer_and_patron_withdraw_routes(self):
        from app.web import web_server
        actor = {"name": "Patron", "role": "patron", "user_id": self.uid}
        ok_open, _, _ = self.cdb.open_cash_day(
            opening_amount=1500.0,
            business_date=self.bdate,
            user_id=self.uid,
            actor=actor,
        )
        self.assertTrue(ok_open)
        self.cdb.set_lower_drawer_vault_balance(2000.0, reason="İlk bakiye", actor=actor, user_id=self.uid)

        client = web_server.app.test_client()
        with mock.patch.object(web_server, "cloud_db", self.cdb), \
             mock.patch.object(web_server, "is_gate_unlocked_request", return_value=True), \
             mock.patch.object(web_server, "get_current_user_id", return_value=self.uid), \
             mock.patch.object(web_server, "get_current_actor", return_value=actor), \
             mock.patch.object(web_server, "enforce_permission", return_value=None), \
             mock.patch.object(web_server, "notify_data_change", return_value=None), \
             mock.patch.object(web_server, "send_push_to_all", return_value=None), \
             mock.patch.object(web_server, "is_real_push_allowed", return_value=False):
            r_get = client.get("/api/cash-day/lower-drawer")
            self.assertEqual(r_get.status_code, 200)
            self.assertAlmostEqual(r_get.get_json()["balance"], 2000.0, places=2)

            r_wd = client.post("/api/pos/patron-withdraw", json={"amount": 400.0, "source": "lower", "confirm_high_amount": True})
            self.assertEqual(r_wd.status_code, 200)
            j_wd = r_wd.get_json()
            self.assertTrue(j_wd["ok"])
            self.assertEqual(j_wd["source"], "lower")
            self.assertAlmostEqual(j_wd["lower_drawer_vault_balance"], 1600.0, places=2)

            r_set = client.post("/api/cash-day/lower-drawer/set", json={"balance": 1800.0, "reason": "Kalibrasyon"})
            self.assertEqual(r_set.status_code, 200)
            self.assertAlmostEqual(r_set.get_json()["balance"], 1800.0, places=2)


if __name__ == "__main__":
    unittest.main()
