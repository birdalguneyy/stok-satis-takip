import os
import re
import tempfile
import unittest
from pathlib import Path

os.environ["GALLUS_DISABLE_FIREBASE_AUTO_INIT"] = "1"

from app.config import get_turkey_now_str
from app.database.connection import Database
from app.database.migrations import run_migrations
from app.web import web_server


class TestReceiptTotalsAndDesktopUI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_receipts.db"
        self.orig_db_path = web_server.cloud_db.db.db_path
        web_server.cloud_db.db.db_path = self.db_path
        web_server.cloud_db._hydration_completed = True
        web_server.cloud_db.firestore_db = None
        run_migrations(web_server.cloud_db.db)

        self.client = web_server.app.test_client()
        self.patron_headers = {"X-Gate-Pin": "0528", "X-Actor-Name": "Patron"}
        self.staff_headers = {"X-Gate-Pin": "2805", "X-Actor-Name": "Kasiyer"}

        self.today = get_turkey_now_str("%Y-%m-%d")
        # Open cash day for today
        r_open = self.client.post(
            "/api/cash-day/open",
            headers=self.patron_headers,
            json={"business_date": self.today, "opening_amount": 200.0},
        )
        self.assertEqual(r_open.status_code, 200)

    def tearDown(self) -> None:
        web_server.cloud_db.db.db_path = self.orig_db_path
        self.tmpdir.cleanup()

    def test_custom_total_override_and_update_pos_sale_recalculation(self) -> None:
        # 1. Sale with 2 items (120 + 85.50 = 205.50) overridden to 200.00 TL (5.50 TL discount)
        r1 = self.client.post(
            "/api/sales",
            headers=self.staff_headers,
            json={
                "items": [
                    {"product_id": 101, "product_name": "Kedi Maması 1kg", "barcode": "101", "unit_price": 120.0, "quantity": 1, "subtotal": 120.0, "unit": "adet"},
                    {"product_id": 102, "product_name": "Açık Mama", "barcode": "102", "unit_price": 171.0, "quantity": 0.5, "subtotal": 85.50, "unit": "kg"},
                ],
                "total_amount": 200.0,
                "payment_method": "nakit",
                "sold_at": f"{self.today} 10:00:00",
                "idempotency_key": "rcpt-test-1",
            },
        )
        self.assertEqual(r1.status_code, 200)
        sale1_id = r1.get_json()["sale_id"]

        # 2. Sale without explicit subtotal key on item (must calculate safely without KeyError)
        r2 = self.client.post(
            "/api/sales",
            headers=self.staff_headers,
            json={
                "items": [
                    {"product_id": 103, "product_name": "Ödül Bisküvi", "barcode": "103", "unit_price": 45.5, "quantity": 2, "unit": "adet"},
                ],
                "payment_method": "kart",
                "sold_at": f"{self.today} 10:15:00",
                "idempotency_key": "rcpt-test-2",
            },
        )
        self.assertEqual(r2.status_code, 200)
        sale2_id = r2.get_json()["sale_id"]

        # Verify cash summary: opening 200 + cash 200 = 400 expected_cash, POS 91.0, total_revenue 291.0
        sm = self.client.get(f"/api/cash-day/summary?date={self.today}", headers=self.patron_headers).get_json()["summary"]
        self.assertAlmostEqual(sm["cash_sales"], 200.0, places=2)
        self.assertAlmostEqual(sm["pos_sales"], 91.0, places=2)
        self.assertAlmostEqual(sm["total_revenue"], 291.0, places=2)
        self.assertAlmostEqual(sm["expected_cash"], 400.0, places=2)

        # 3. Edit sale1 total from 200.00 -> 180.00 TL via /api/pos/recent-sales/<id>/update
        r_upd = self.client.post(
            f"/api/pos/recent-sales/{sale1_id}/update",
            headers=self.staff_headers,
            json={"total_amount": 180.0, "payment_method": "nakit"},
        )
        self.assertEqual(r_upd.status_code, 200)
        self.assertTrue(r_upd.get_json()["ok"])

        sm2 = self.client.get(f"/api/cash-day/summary?date={self.today}", headers=self.patron_headers).get_json()["summary"]
        self.assertAlmostEqual(sm2["cash_sales"], 180.0, places=2)
        self.assertAlmostEqual(sm2["pos_sales"], 91.0, places=2)
        self.assertAlmostEqual(sm2["total_revenue"], 271.0, places=2)
        self.assertAlmostEqual(sm2["expected_cash"], 380.0, places=2)

        # 4. Cancel sale2 -> must be excluded from cash summary & sales analytics
        r_canc = self.client.post(
            f"/api/pos/recent-sales/{sale2_id}/cancel",
            headers=self.staff_headers,
            json={"cancel_reason": "Test iptal"},
        )
        self.assertEqual(r_canc.status_code, 200)

        sm3 = self.client.get(f"/api/cash-day/summary?date={self.today}", headers=self.patron_headers).get_json()["summary"]
        self.assertAlmostEqual(sm3["pos_sales"], 0.0, places=2)
        self.assertAlmostEqual(sm3["total_revenue"], 180.0, places=2)

        an = web_server.cloud_db.get_sales_analytics(user_id=999, start_date=self.today, end_date=self.today)
        self.assertAlmostEqual(an["total_revenue"], 180.0, places=2)
        self.assertEqual(an["total_transactions"], 1)

    def test_frontend_has_no_electron_broken_prompt_or_confirm_and_fixes_totals(self) -> None:
        root = Path(__file__).resolve().parents[1]
        index_html = (root / "app" / "web" / "static" / "index.html").read_text(encoding="utf-8")
        desktop_js = (root / "app" / "web" / "static" / "js" / "desktop-modules.js").read_text(encoding="utf-8")

        # No native window.prompt(...) (broken in Electron) or native confirm(...)
        for label, src in [("index.html", index_html), ("desktop-modules.js", desktop_js)]:
            # Exclude deferredPrompt.prompt() and HTML comments
            cleaned = re.sub(r"<!--[\s\S]*?-->", "", src)
            cleaned = cleaned.replace("deferredPrompt.prompt()", "")
            self.assertIsNone(re.search(r"(?<![.\w])prompt\s*\(", cleaned), f"Native prompt() found in {label}")
            self.assertIsNone(re.search(r"(?<![.\w])confirm\s*\(", cleaned), f"Native confirm() found in {label}")

        # Custom Electron-safe modal exists and is used by editPOSTotalAmount
        self.assertIn("function askUniversalPrompt(", index_html)
        self.assertIn("window.askUniversalPrompt = askUniversalPrompt;", index_html)
        self.assertIn("async function editPOSTotalAmount()", index_html)
        self.assertIn("activeGrpSales", index_html)
        # Electron silent auto-print wired with isolated receipt HTML + direct POS-80 RAW ESC/POS receiptData
        self.assertIn("window.gallusDesktop.hardware.printReceipt({ silent: true, html: standaloneHtml, receiptData })", index_html)
        self.assertIn("function openMiddayCloseModal()", index_html)
        self.assertIn("function snoozeMiddayClose(", index_html)
        self.assertNotIn("gm-inline-pm-row", index_html)
        printer_js = (root / "electron" / "hardware" / "printer-adapter.js").read_text(encoding="utf-8")
        self.assertIn("const useSilent = options.silent !== false;", printer_js)

    def test_admin_veresiye_set_balance_does_not_affect_sales_or_cash(self) -> None:
        r_cust = self.client.post(
            "/api/credit/customers",
            headers=self.patron_headers,
            json={"name": "Mehmet Veresiye", "phone": "05320001122"},
        )
        self.assertEqual(r_cust.status_code, 200)
        cid = r_cust.get_json()["customer"]["id"]

        # 500 TL veresiye sale
        r_sale = self.client.post(
            "/api/sales",
            headers=self.staff_headers,
            json={
                "items": [{"product_id": 201, "product_name": "Köpek Maması", "barcode": "201", "unit_price": 500.0, "quantity": 1, "subtotal": 500.0, "unit": "adet"}],
                "total_amount": 500.0,
                "payment_method": "veresiye",
                "customer_id": cid,
                "sold_at": f"{self.today} 11:00:00",
                "idempotency_key": "ver-adj-sale-1",
            },
        )
        self.assertEqual(r_sale.status_code, 200)

        sm_before = self.client.get(f"/api/cash-day/summary?date={self.today}", headers=self.patron_headers).get_json()["summary"]

        # Patron directly adjusts balance 500 -> 320 TL
        r_adj = self.client.post(
            f"/api/credit/customers/{cid}/adjust",
            headers=self.patron_headers,
            json={"adjustment_type": "set_balance", "amount": 320.0, "reason": "Eski hesap mutabakatı"},
        )
        self.assertEqual(r_adj.status_code, 200)
        self.assertTrue(r_adj.get_json()["ok"])
        self.assertAlmostEqual(r_adj.get_json()["adjustment"]["new_balance"], 320.0, places=2)

        # Patron sets balance directly to 0 TL
        r_zero = self.client.post(
            f"/api/credit/customers/{cid}/adjust",
            headers=self.patron_headers,
            json={"adjustment_type": "set_balance", "amount": 0.0, "reason": "Borç sıfırlama düzeltmesi"},
        )
        self.assertEqual(r_zero.status_code, 200)
        self.assertAlmostEqual(r_zero.get_json()["adjustment"]["new_balance"], 0.0, places=2)

        # Sales & cash summary MUST be completely unaffected
        sm_after = self.client.get(f"/api/cash-day/summary?date={self.today}", headers=self.patron_headers).get_json()["summary"]
        self.assertEqual(sm_after["total_revenue"], sm_before["total_revenue"])
        self.assertEqual(sm_after["cash_sales"], sm_before["cash_sales"])
        self.assertEqual(sm_after["pos_sales"], sm_before["pos_sales"])
        self.assertEqual(sm_after["credit_sales"], sm_before["credit_sales"])
        self.assertEqual(sm_after["expected_cash"], sm_before["expected_cash"])

    def test_expense_and_patron_withdraw_send_push_notifications(self) -> None:
        from app.services import push_service

        push_service.clear_mock_push_log()

        r_exp = self.client.post(
            "/api/expenses",
            headers=self.staff_headers,
            json={"title": "Elektrik Faturası", "amount": 425.0, "category": "Fatura", "payment_method": "nakit", "expense_date": self.today},
        )
        self.assertEqual(r_exp.status_code, 200)

        r_pw = self.client.post(
            "/api/pos/patron-withdraw",
            headers=self.staff_headers,
            json={"amount": 1000.0, "note": "Toptancı ödemesi"},
        )
        self.assertEqual(r_pw.status_code, 200)

        r_cm = self.client.post(
            "/api/cash-movements",
            headers=self.patron_headers,
            json={"movement_type": "kasa_cikis", "category": "patron_cekis", "amount": 500.0, "description": "Patron nakit çekimi", "movement_date": f"{self.today} 12:00:00"},
        )
        self.assertEqual(r_cm.status_code, 200)

        log = push_service.get_mock_push_log()
        titles = [entry.get("title", "") for entry in log]
        self.assertTrue(any("Yeni Gider" in t and "425.00" in t for t in titles), f"Missing expense push in {titles}")
        self.assertTrue(any("Patron Nakit Aldı" in t and "1000.00" in t for t in titles), f"Missing POS patron withdraw push in {titles}")
        self.assertTrue(any("Patron Nakit Aldı" in t and "500.00" in t for t in titles), f"Missing cash_movements patron withdraw push in {titles}")

    def test_patron_withdraw_subtracts_from_expected_cash_and_preserves_pos_and_veresiye(self) -> None:
        # Opening is 200.0 TL -> add 4800.0 TL cash sale => 5000.0 TL cash in drawer
        r_cash = self.client.post(
            "/api/sales",
            headers=self.patron_headers,
            json={
                "items": [{"product_id": 201, "product_name": "Kedi Maması 15kg", "barcode": "201", "unit_price": 4800.0, "quantity": 1, "subtotal": 4800.0, "unit": "adet"}],
                "total_amount": 4800.0,
                "payment_method": "nakit",
                "sold_at": f"{self.today} 11:00:00",
                "idempotency_key": "cash-5000-test",
            },
        )
        self.assertEqual(r_cash.status_code, 200)

        # Add 1500.0 TL POS sale
        r_pos = self.client.post(
            "/api/sales",
            headers=self.patron_headers,
            json={
                "items": [{"product_id": 202, "product_name": "Köpek Maması", "barcode": "202", "unit_price": 1500.0, "quantity": 1, "subtotal": 1500.0, "unit": "adet"}],
                "total_amount": 1500.0,
                "payment_method": "kart",
                "sold_at": f"{self.today} 11:10:00",
                "idempotency_key": "pos-1500-test",
            },
        )
        self.assertEqual(r_pos.status_code, 200)

        # Add 800.0 TL Veresiye sale
        r_cust = self.client.post(
            "/api/credit/customers",
            headers=self.patron_headers,
            json={"name": "Veresiye KPI Müşteri", "phone": "5552223344"},
        )
        self.assertEqual(r_cust.status_code, 200)
        cid = r_cust.get_json()["customer"]["id"]
        r_ver = self.client.post(
            "/api/sales",
            headers=self.patron_headers,
            json={
                "items": [{"product_id": 203, "product_name": "Yumurta 30'lu", "barcode": "203", "unit_price": 800.0, "quantity": 1, "subtotal": 800.0, "unit": "adet"}],
                "total_amount": 800.0,
                "payment_method": "veresiye",
                "customer_id": cid,
                "sold_at": f"{self.today} 11:20:00",
                "idempotency_key": "veresiye-800-test",
            },
        )
        self.assertEqual(r_ver.status_code, 200)

        # Before patron withdrawal: expected_cash = 5000.0, expected_pos = 1500.0, credit_sales = 800.0
        sm_before = self.client.get(f"/api/cash-day/summary?date={self.today}", headers=self.patron_headers).get_json()["summary"]
        self.assertAlmostEqual(sm_before["expected_cash"], 5000.0, places=2)
        self.assertAlmostEqual(sm_before["expected_pos"], 1500.0, places=2)
        self.assertAlmostEqual(sm_before["credit_sales"], 800.0, places=2)

        # Patron withdraws 2000.0 TL cash
        r_pw = self.client.post(
            "/api/pos/patron-withdraw",
            headers=self.patron_headers,
            json={"amount": 2000.0, "note": "Patron kasadan nakit aldı"},
        )
        self.assertEqual(r_pw.status_code, 200)

        # After patron withdrawal: expected_cash MUST be 3000.0, POS still 1500.0, Veresiye still 800.0
        sm_after = self.client.get(f"/api/cash-day/summary?date={self.today}", headers=self.patron_headers).get_json()["summary"]
        self.assertAlmostEqual(sm_after["patron_withdrawals"], 2000.0, places=2)
        self.assertAlmostEqual(sm_after["expected_cash"], 3000.0, places=2)
        self.assertAlmostEqual(sm_after["expected_pos"], 1500.0, places=2)
        self.assertAlmostEqual(sm_after["credit_sales"], 800.0, places=2)


if __name__ == "__main__":
    unittest.main()
