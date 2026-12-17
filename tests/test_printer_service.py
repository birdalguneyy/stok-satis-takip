import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services import printer_service as ps


class TestPrinterService(unittest.TestCase):
    def test_detect_thermal_printer_prefers_non_copy_pos80(self) -> None:
        printers = [
            "Microsoft Print to PDF",
            "POS-80(copy of 2)",
            "POS-80(copy of 1)",
            "POS-80",
            "Canon G3000 series Printer",
        ]
        self.assertEqual(ps.detect_thermal_printer(printers), "POS-80")

    def test_render_receipt_and_escpos_bytes_for_both_channels(self) -> None:
        for channel in ("magaza", "internet"):
            img = ps.render_receipt_image(
                {
                    "sale_id": 77,
                    "sold_at": "2026-12-09 18:10:00",
                    "channel": channel,
                    "customer_name": "Çağlar Şahin",
                    "note": "Trendyol Siparişi" if channel == "internet" else "Hızlı teslim",
                    "total_amount": 325.5,
                    "items": [
                        {
                            "product_name": "Kedi Maması Somonlu 10 kg",
                            "quantity": 1,
                            "unit": "adet",
                            "unit_price": 350.0,
                            "subtotal": 350.0,
                        }
                    ],
                },
                store_name="SİPARİŞ BİLGİ FİŞİ",
                paper_width_mm=80,
            )
            self.assertEqual(img.size[0], 576)
            self.assertGreater(img.size[1], 250)

            raw = ps.image_to_escpos_bytes(img, auto_cut=True)
            self.assertTrue(raw.startswith(b"\x1b\x40"))
            self.assertIn(b"\x1d\x76\x30\x00", raw)
            self.assertTrue(raw.endswith(b"\x1b\x64\x01\x1d\x56\x42\x00"))

            raw_no_cut = ps.image_to_escpos_bytes(img, auto_cut=False)
            self.assertFalse(raw_no_cut.endswith(b"\x1d\x56\x42\x00"))

    def test_veresiye_receipt_detection_and_taller_banner(self) -> None:
        base_sale = {
            "sale_id": 88,
            "sold_at": "2026-12-09 18:30:00",
            "channel": "magaza",
            "customer_name": "Ali Demir",
            "note": "Mobil POS Satış",
            "total_amount": 200.0,
            "items": [{"product_name": "Tavuk Yemi 25 kg", "quantity": 1, "unit": "adet", "unit_price": 200.0, "subtotal": 200.0}],
        }
        normal_img = ps.render_receipt_image(base_sale)
        veresiye_sale = dict(base_sale, note="VERESİYE")
        self.assertTrue(ps._is_veresiye_sale(veresiye_sale))
        veresiye_img = ps.render_receipt_image(veresiye_sale)
        # Veresiye banner adds substantial vertical height at top of slip
        self.assertGreater(veresiye_img.size[1], normal_img.size[1] + 50)

    def test_render_day_close_image_contains_all_details(self) -> None:
        summary = {
            "business_date": "2026-12-09",
            "opening_amount": 500.0,
            "cash_sales": 1200.0,
            "cash_sales_count": 5,
            "pos_sales": 850.0,
            "pos_sales_count": 3,
            "credit_sales": 300.0,
            "credit_sales_count": 1,
            "internet_sales": 400.0,
            "internet_sales_count": 2,
            "total_revenue": 2750.0,
            "total_sales_count": 11,
            "credit_collections_cash": 150.0,
            "credit_collections_pos": 100.0,
            "other_cash_in": 0.0,
            "patron_withdrawals": 200.0,
            "other_cash_out": 0.0,
            "cash_expenses": 50.0,
            "card_expenses": 0.0,
            "total_expenses": 50.0,
            "expected_cash": 1600.0,
            "expected_pos": 950.0,
            "has_difference": False,
            "upper_drawer_cash": 300.0,
            "lower_drawer_cash": 1300.0,
            "expenses": [{"title": "Poşet", "amount": 50.0, "payment_method": "nakit", "status": "active"}],
            "comparison": {
                "cash": {"expected": 1600.0, "actual": 1600.0, "diff": 0.0},
                "pos": {"expected": 950.0, "actual": 950.0, "diff": 0.0},
            },
            "day": {
                "opened_by": "Çalışan",
                "closed_by": "Çalışan",
                "closed_at": "2026-12-09 19:00:00",
                "closing_note": "Her şey denk",
            },
        }
        img = ps.render_day_close_image(summary)
        self.assertEqual(img.size[0], 576)
        self.assertGreater(img.size[1], 500)
        raw = ps.image_to_escpos_bytes(img, auto_cut=True)
        self.assertTrue(raw.endswith(b"\x1b\x64\x01\x1d\x56\x42\x00"))

    def test_get_cash_summary_uses_edited_total_amount_over_stale_paid_fields(self) -> None:
        from app.database.cloud_db import CloudDatabase
        from app.database.connection import Database
        from app.database.migrations import run_migrations

        db = Database()
        orig_path = db.db_path
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                db.db_path = Path(tmpdir) / "test_cash.db"
                run_migrations(db)
                cdb = CloudDatabase()
                cdb.db = db
                b_date = "2026-12-09"
                cdb.open_cash_day(opening_amount=100.0, business_date=b_date, user_id=1)
                with db.get_connection() as conn:
                    # Nakit satış: total_amount 400'e düzenlenmiş ama paid_cash_amount 500 kalmış
                    conn.execute(
                        """
                        INSERT INTO sales (user_id, total_amount, item_count, sold_at, channel, payment_method, paid_cash_amount, paid_pos_amount, status)
                        VALUES (1, 400.0, 1, '2026-12-09 12:00:00', 'magaza', 'nakit', 500.0, 0.0, 'active')
                        """
                    )
                    # POS satış: total_amount 250'ye düzenlenmiş ama paid_pos_amount 300 kalmış
                    conn.execute(
                        """
                        INSERT INTO sales (user_id, total_amount, item_count, sold_at, channel, payment_method, paid_cash_amount, paid_pos_amount, status)
                        VALUES (1, 250.0, 1, '2026-12-09 13:00:00', 'magaza', 'kart', 0.0, 300.0, 'active')
                        """
                    )
                summary = cdb.get_cash_summary(business_date=b_date, user_id=1)
                self.assertEqual(summary["cash_sales"], 400.0)
                self.assertEqual(summary["pos_sales"], 250.0)
                self.assertEqual(summary["credit_sales"], 0.0)
                self.assertEqual(summary["total_revenue"], 650.0)
                self.assertEqual(summary["expected_cash"], 500.0)  # 100 açılış + 400 nakit
            finally:
                db.db_path = orig_path

    def test_recover_missing_veresiye_records_from_sales_and_collections(self) -> None:
        from app.database.cloud_db import CloudDatabase
        from app.database.connection import Database
        from app.database.migrations import run_migrations

        db = Database()
        orig_path = db.db_path
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                db.db_path = Path(tmpdir) / "test_recover_credit.db"
                run_migrations(db)
                cdb = CloudDatabase()
                cdb.db = db
                cdb._hydration_completed = True
                with db.get_connection() as conn:
                    conn.execute("PRAGMA foreign_keys = OFF")
                    # Simulate Render cold-start: sales & tahsilat pulled from Firestore,
                    # but credit_customers and borc credit_transactions were missing!
                    conn.execute(
                        """
                        INSERT INTO sales (id, user_id, total_amount, item_count, sold_at, channel, payment_method, customer_id, customer_name, paid_cash_amount, paid_pos_amount, credit_amount, status)
                        VALUES (10, 1, 500.0, 1, '2026-12-08 14:00:00', 'magaza', 'veresiye', 7, 'Ahmet Yılmaz', 0.0, 0.0, 500.0, 'active')
                        """
                    )
                    conn.execute(
                        """
                        INSERT INTO credit_transactions (id, user_id, customer_id, tx_type, payment_method, amount_kurus, signed_kurus, description, tx_date, status)
                        VALUES (99, 1, 7, 'tahsilat', 'nakit', 20000, -20000, 'Kısmi tahsilat', '2026-12-09 10:00:00', 'active')
                        """
                    )

                res = cdb.get_credit_customers(user_id=1)
                customers = res["customers"]
                self.assertEqual(len(customers), 1)
                self.assertEqual(customers[0]["id"], 7)
                self.assertEqual(customers[0]["name"], "Ahmet Yılmaz")
                # 500 TL borç - 200 TL tahsilat = 300 TL kalan bakiye!
                self.assertAlmostEqual(customers[0]["balance"], 300.0, places=2)
            finally:
                db.db_path = orig_path

    def test_settings_save_and_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir) / "printer_settings.json"
            with patch.object(ps, "PRINTER_SETTINGS_PATH", tmp_path):
                saved = ps.save_printer_settings(
                    {
                        "enabled": False,
                        "printer_name": "POS-80",
                        "store_name": "GALLUS MAMA",
                        "auto_cut": False,
                    }
                )
                self.assertFalse(saved["enabled"])
                self.assertEqual(saved["printer_name"], "POS-80")
                self.assertEqual(saved["store_name"], "GALLUS MAMA")
                self.assertFalse(saved["auto_cut"])

                loaded = ps.load_printer_settings()
                self.assertEqual(loaded["store_name"], "GALLUS MAMA")
                self.assertFalse(loaded["enabled"])


if __name__ == "__main__":
    unittest.main()
