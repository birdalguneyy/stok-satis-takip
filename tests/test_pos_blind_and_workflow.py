import unittest
from unittest.mock import patch

from app.config import DATA_DIR
from app.database.connection import Database
from app.database.migrations import run_migrations
from app.web.web_server import (
    EXPECTED_GATE_TOKEN,
    EXPECTED_STAFF_GATE_TOKEN,
    _sale_idempotency_cache,
    app,
    blocked_ips,
    cloud_db,
    failed_pin_attempts,
)


class TestPosBlindAndWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_db_path = DATA_DIR / "test_pos_blind_workflow.db"
        if cls.test_db_path.exists():
            cls.test_db_path.unlink()
        cls.db = Database.reset_instance(cls.test_db_path)
        run_migrations()
        cloud_db.db = cls.db
        cloud_db.firestore_db = None
        cls.client = app.test_client()
        cls.patron_headers = {
            "X-Gate-Token": EXPECTED_GATE_TOKEN,
            "User-Agent": "Mozilla/5.0",
            "X-Actor-Name": "Patron Birdal",
        }
        cls.staff_headers = {
            "X-Gate-Token": EXPECTED_STAFF_GATE_TOKEN,
            "User-Agent": "Mozilla/5.0",
            "X-Actor-Name": "Kasiyer Elif",
        }

    @classmethod
    def tearDownClass(cls):
        Database.reset_instance()
        if hasattr(cls, "test_db_path") and cls.test_db_path.exists():
            try:
                cls.test_db_path.unlink()
            except Exception:
                pass

    def setUp(self):
        failed_pin_attempts.clear()
        blocked_ips.clear()
        _sale_idempotency_cache.clear()
        with cloud_db.db.get_connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO users (id, company_name, full_name, phone, email, password_hash, role)
                VALUES (1, 'Test Market', 'Patron Birdal', '05550000000', 'p@test.com', '', 'patron')
                """
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO products (
                    id, user_id, category_id, name, barcode, purchase_price, sale_price,
                    stock_quantity, critical_stock_level, unit, is_active, synced_to_cloud
                ) VALUES (801, 1, 1, 'Yumurta 30lu', '8690801', 120.0, 180.0, 200.0, 5.0, 'adet', 1, 1)
                """
            )
            conn.execute("DELETE FROM credit_transactions")
            conn.execute("DELETE FROM sale_items")
            conn.execute("DELETE FROM sales")
            conn.execute("DELETE FROM credit_customers")
            conn.execute("DELETE FROM expenses")
            conn.execute("DELETE FROM cash_movements")
            conn.execute("DELETE FROM cash_days")

    def test_upper_lower_drawer_carryover_and_morning_mismatch_guard(self):
        """Akşam ayrılan bozuk para (üst çekmece) ertesi sabah kontrol edilmeli; yanlış girilirse uyarmalı."""
        # Dün günü aç ve 2000 TL nakit (270 TL üst çekmece bozuk, 1730 TL alt çekmece) ile kapat
        yesterday = "2026-01-10"
        r_op = self.client.post(
            "/api/cash-day/open",
            headers=self.patron_headers,
            json={"business_date": yesterday, "opening_amount": 2000.0},
        )
        self.assertEqual(r_op.status_code, 200)

        with patch("app.web.web_server.send_push_to_all") as mock_push:
            r_cl = self.client.post(
                "/api/cash-day/close",
                headers=self.patron_headers,
                json={
                    "business_date": yesterday,
                    "counted_cash": 2000.0,
                    "entered_pos_total": 0.0,
                    "upper_drawer_cash": 270.0,
                },
            )
            self.assertEqual(r_cl.status_code, 200)
            rec = r_cl.get_json()["reconciliation"]
            self.assertAlmostEqual(rec["upper_drawer_cash"], 270.0, places=2)
            self.assertAlmostEqual(rec["lower_drawer_cash"], 1730.0, places=2)

        # Bugün sabah çalışan 250 TL girerse uyuşmazlık uyarısı (409 carryover_mismatch) dönmeli
        r_bad = self.client.post(
            "/api/cash-day/open",
            headers=self.staff_headers,
            json={"opening_amount": 250.0, "check_carryover": True},
        )
        self.assertEqual(r_bad.status_code, 409)
        bad_json = r_bad.get_json()
        self.assertTrue(bad_json["carryover_mismatch"])
        self.assertIn("uyuşmuyor", bad_json["message"])

        # Çalışan tekrar sayıp 270 TL girerse sorunsuz açılmalı
        r_good = self.client.post(
            "/api/cash-day/open",
            headers=self.staff_headers,
            json={"opening_amount": 270.0, "check_carryover": True},
        )
        self.assertEqual(r_good.status_code, 200)
        self.assertTrue(r_good.get_json()["ok"])

    def test_veresiye_collection_in_recent5_and_debt_zero_writeoff(self):
        """Nesrin Abla kısmi ödeme + 360 TL borca 350 TL alıp borcu sıfırlama + Son 5 İşlemde görünme ve iptal."""
        self.client.post("/api/cash-day/open", headers=self.staff_headers, json={"opening_amount": 200.0})

        # 1) Ahmet Yılmaz'a 360 TL veresiye satış
        r_sale = self.client.post(
            "/api/sales",
            headers=self.staff_headers,
            json={
                "items": [{"product_id": 801, "product_name": "Yumurta 30lu", "barcode": "8690801", "unit_price": 180.0, "quantity": 2, "subtotal": 360.0}],
                "total_amount": 360.0,
                "payment_method": "veresiye",
                "customer_name": "Ahmet Yılmaz",
                "idempotency_key": "ahmet_360",
            },
        )
        self.assertEqual(r_sale.status_code, 200)

        custs = self.client.get("/api/credit/customers?search=Ahmet", headers=self.staff_headers).get_json()["customers"]
        ahmet_id = custs[0]["id"]
        self.assertAlmostEqual(custs[0]["balance"], 360.0, places=2)

        # 2) Ahmet 350 TL nakit verir, kalan 10 TL silinerek borç sıfırlanır (clear_remaining_debt=True)
        r_col = self.client.post(
            "/api/credit/collections",
            headers=self.staff_headers,
            json={
                "customer_id": ahmet_id,
                "amount": 350.0,
                "payment_method": "nakit",
                "clear_remaining_debt": True,
            },
        )
        self.assertEqual(r_col.status_code, 200)
        col_data = r_col.get_json()["collection"]
        self.assertAlmostEqual(col_data["new_balance"], 0.0, places=2)
        self.assertAlmostEqual(col_data["discount_amount"], 10.0, places=2)

        # Kasaya SADECE alınan 350 TL girmeli (200 + 350 = 550 TL)
        s_mid = self.client.get("/api/cash-day/summary", headers=self.patron_headers).get_json()["summary"]
        self.assertAlmostEqual(s_mid["expected_cash"], 550.0, places=2)

        # Son 5 İşlem listesinde bu veresiye ödemesi gözükmeli
        recent = self.client.get("/api/sales/recent?limit=5", headers=self.staff_headers).get_json()["sales"]
        col_items = [x for x in recent if x.get("entry_type") == "collection"]
        self.assertEqual(len(col_items), 1)
        tx_id = col_items[0]["id"]

        # Son 5 İşlem'den bu tahsilat iptal edilirse hem 350 TL hem 10 TL silinen fark geri alınmalı -> borç tekrar 360 TL!
        r_canc = self.client.post(f"/api/pos/recent-collections/{tx_id}/cancel", headers=self.staff_headers, json={})
        self.assertEqual(r_canc.status_code, 200)
        custs_after = self.client.get("/api/credit/customers?search=Ahmet", headers=self.staff_headers).get_json()["customers"]
        self.assertAlmostEqual(custs_after[0]["balance"], 360.0, places=2)

    def test_expense_500_to_50_edit_delete_patron_withdraw_and_blind_check(self):
        """500 TL yanlış giderin 50 TL'ye düzeltilmesi, silinmesi, Patron 1000 TL çekimi, kör açık kontrolü ve Patron raporu."""
        self.client.post("/api/cash-day/open", headers=self.staff_headers, json={"opening_amount": 500.0})

        # 1) 1600 TL nakit satış -> kasa 2100 TL
        r_s = self.client.post(
            "/api/sales",
            headers=self.staff_headers,
            json={
                "items": [{"product_id": 801, "product_name": "Yumurta 30lu", "barcode": "8690801", "unit_price": 1600.0, "quantity": 1, "subtotal": 1600.0}],
                "total_amount": 1600.0,
                "payment_method": "nakit",
                "idempotency_key": "sale_1600",
            },
        )
        self.assertEqual(r_s.status_code, 200)
        sale_id = self.client.get("/api/sales/recent?limit=1", headers=self.staff_headers).get_json()["sales"][0]["id"]

        # Son 5 satıştan düzenleme testi (1600 -> 1550 TL)
        r_s_upd = self.client.post(
            f"/api/pos/recent-sales/{sale_id}/update",
            headers=self.staff_headers,
            json={"total_amount": 1550.0, "payment_method": "nakit"},
        )
        self.assertEqual(r_s_upd.status_code, 200)

        # 2) Çalışan yanlışlıkla 500 TL gider yazar, sonra 50 TL 'Ekmek almak için' olarak düzeltir
        r_e1 = self.client.post(
            "/api/cash-day/update-values",
            headers=self.staff_headers,
            json={"new_expenses": [{"title": "Ekmek", "amount": 500.0, "payment_method": "nakit"}]},
        )
        self.assertEqual(r_e1.status_code, 200)
        exp_id = r_e1.get_json()["summary"]["expenses"][0]["id"]

        r_e_upd = self.client.post(
            f"/api/pos/expenses/{exp_id}/update",
            headers=self.staff_headers,
            json={"amount": 50.0, "title": "Ekmek almak için", "note": "Ekmek almak için", "payment_method": "nakit"},
        )
        self.assertEqual(r_e_upd.status_code, 200)

        # 3) Yanlış girilen ikinci bir gideri (80 TL) siler
        r_e2 = self.client.post(
            "/api/cash-day/update-values",
            headers=self.staff_headers,
            json={"new_expenses": [{"title": "Hatalı gider", "amount": 80.0, "payment_method": "nakit"}]},
        )
        exp2_id = [e["id"] for e in r_e2.get_json()["summary"]["expenses"] if e["title"] == "Hatalı gider"][0]
        r_e_del = self.client.post(f"/api/pos/expenses/{exp2_id}/cancel", headers=self.staff_headers, json={})
        self.assertEqual(r_e_del.status_code, 200)

        # 4) Patron POS'tan notsuz '1000 TL aldım' yazar
        r_pw = self.client.post(
            "/api/pos/patron-withdraw",
            headers=self.staff_headers,
            json={"amount": 1000.0},
        )
        self.assertEqual(r_pw.status_code, 200)

        # Beklenen nakit = 500 (Sabah) + 1550 (Satış) - 50 (Ekmek) - 1000 (Patron aldı) = 1000 TL!
        # Çalışan gün sonunda 950 TL nakit girerse -> 50 TL AÇIK uyarısı vermeli!
        r_chk = self.client.post(
            "/api/cash-day/check-blind",
            headers=self.staff_headers,
            json={"counted_cash": 950.0, "entered_pos_total": 0.0},
        )
        self.assertEqual(r_chk.status_code, 200)
        chk = r_chk.get_json()
        self.assertTrue(chk["has_difference"])
        self.assertAlmostEqual(chk["cash_diff"], -50.0, places=2)
        self.assertIn("50.00 ₺ AÇIK", chk["employee_message"])

        # 5) Patron ekranında (/api/reports/cancelled) hem silinen 80 TL gider hem de 500->50 düzeltmesi gözükmeli!
        r_rep = self.client.get("/api/reports/cancelled", headers=self.patron_headers).get_json()["report"]
        self.assertGreaterEqual(r_rep["total_count"], 1)
        self.assertGreaterEqual(r_rep["modified_count"], 2)
        mod_actions = [m["action"] for m in r_rep["modified_records"]]
        self.assertIn("EXPENSE_UPDATE", mod_actions)
        self.assertIn("SALE_POS_UPDATE", mod_actions)

    def test_single_button_insist_drawer_split_and_patron_notifications(self):
        """Tek buton kontrol + ısrar + bütün/bozuk para toplam doğrulaması + eksi/artı/denk Patron bildirim metinleri."""
        self.client.post("/api/cash-day/open", headers=self.staff_headers, json={"opening_amount": 300.0})
        self.client.post(
            "/api/sales",
            headers=self.staff_headers,
            json={
                "items": [{"product_id": 801, "product_name": "Yumurta 30lu", "barcode": "8690801", "unit_price": 700.0, "quantity": 1, "subtotal": 700.0}],
                "total_amount": 700.0,
                "payment_method": "nakit",
                "idempotency_key": "sale_700_insist",
            },
        )
        # Beklenen nakit = 300 + 700 = 1000 TL, Ciro = 700 TL.
        # Çalışan ısrarla 950 TL onaylarsa 'patrona bildirilerek yollanıyor' mesajı dönmeli:
        r_ins = self.client.post(
            "/api/cash-day/check-blind",
            headers=self.staff_headers,
            json={"counted_cash": 950.0, "entered_pos_total": 0.0, "insist": True},
        ).get_json()
        self.assertTrue(r_ins["has_difference"])
        self.assertTrue(r_ins["insisted"])
        self.assertIn("patrona bildirilerek yollanıyor", r_ins["employee_message"])

        # Bütün para (700) + Bozuk para (200) = 900 != 950 ise reddetmeli:
        r_bad_split = self.client.post(
            "/api/cash-day/close",
            headers=self.staff_headers,
            json={
                "counted_cash": 950.0,
                "entered_pos_total": 0.0,
                "lower_drawer_cash": 700.0,
                "upper_drawer_cash": 200.0,
                "confirm_insist": True,
            },
        )
        self.assertEqual(r_bad_split.status_code, 400)

        # Doğru ayrım: Bütün para (700) + Bozuk para (250) = 950 -> notsuz confirm_insist ile kapanmalı ve -50 (Nakit eksik) bildirimi üretmeli!
        r_close = self.client.post(
            "/api/cash-day/close",
            headers=self.staff_headers,
            json={
                "counted_cash": 950.0,
                "entered_pos_total": 0.0,
                "lower_drawer_cash": 700.0,
                "upper_drawer_cash": 250.0,
                "confirm_insist": True,
            },
        )
        self.assertEqual(r_close.status_code, 200)
        cj = r_close.get_json()
        self.assertIn("700.00 ₺ tutarlık iş oldu", cj["patron_notification"]["body"])
        self.assertIn("-50.00 ₺ fark var (Nakit eksik)", cj["patron_notification"]["body"])
        self.assertIn("Alt Çekmece (Bütün Para): 700.00 ₺", cj["patron_notification"]["body"])
        self.assertIn("Üst Çekmece (Bozuk Para): 250.00 ₺", cj["patron_notification"]["body"])

    def test_idempotency_hourly_operations_and_camera_drive_config(self):
        """Aynı idempotency_key ile mükerrer satış engellenmeli, farklı key'li aynı tutarlı satışlar eksiksiz kaydolmalı ve saatlik özet çalışmalı."""
        self.client.post("/api/cash-day/open", headers=self.staff_headers, json={"opening_amount": 200.0})
        payload1 = {
            "items": [{"product_id": 801, "product_name": "Yumurta 30lu", "barcode": "8690801", "unit_price": 300.0, "quantity": 1, "subtotal": 300.0}],
            "total_amount": 300.0,
            "payment_method": "nakit",
            "idempotency_key": "idem_key_A",
        }
        r1 = self.client.post("/api/sales", headers=self.staff_headers, json=payload1)
        self.assertEqual(r1.status_code, 200)
        self.assertTrue(r1.get_json()["server_saved"])

        # Aynı key ile tekrar gönderim -> aynı sale_id dönmeli, 2. kez yazmamalı
        r1_dup = self.client.post("/api/sales", headers=self.staff_headers, json=payload1)
        self.assertEqual(r1_dup.status_code, 200)
        self.assertEqual(r1_dup.get_json()["sale_id"], r1.get_json()["sale_id"])

        # Farklı key ile aynı tutarlı ikinci satış -> mutlaka kaydolmalı!
        payload2 = {**payload1, "idempotency_key": "idem_key_B"}
        r2 = self.client.post("/api/sales", headers=self.staff_headers, json=payload2)
        self.assertEqual(r2.status_code, 200)

        # Patron çekimi + saatlik özet
        self.client.post("/api/pos/patron-withdraw", headers=self.patron_headers, json={"amount": 150.0})

        r_hr_staff = self.client.get("/api/reports/hourly-operations", headers=self.staff_headers)
        self.assertEqual(r_hr_staff.status_code, 403)

        r_hr = self.client.get("/api/reports/hourly-operations", headers=self.patron_headers)
        self.assertEqual(r_hr.status_code, 200)
        rep = r_hr.get_json()["report"]
        self.assertGreaterEqual(rep["total_events"], 3)
        total_sales_in_hours = sum(h["sales_total"] for h in rep["hours"])
        self.assertAlmostEqual(total_sales_in_hours, 600.0, places=2)

        # Google Drive kamera klasörü ayarı
        r_drv = self.client.post(
            "/api/camera/drive-config",
            headers=self.patron_headers,
            json={"drive_folder_url": "https://drive.google.com/drive/folders/test123", "camera_name": "Tapo C200"},
        )
        self.assertEqual(r_drv.status_code, 200)
        self.assertEqual(r_drv.get_json()["config"]["drive_folder_url"], "https://drive.google.com/drive/folders/test123")


if __name__ == "__main__":
    unittest.main()
