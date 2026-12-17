import os
import unittest
from unittest.mock import patch

os.environ["GALLUS_DISABLE_FIREBASE_AUTO_INIT"] = "1"

from app.config import DATA_DIR, STAFF_PIN, get_turkey_now_str
from app.database.connection import Database
from app.database.migrations import run_migrations
from app.web.web_server import (
    EXPECTED_GATE_TOKEN,
    EXPECTED_STAFF_GATE_TOKEN,
    app,
    blocked_ips,
    cloud_db,
    failed_pin_attempts,
)


class TestGallusDesktopPlatform(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_db_path = DATA_DIR / "test_gallus_desktop_platform.db"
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
            "X-Device-Id": "gm-win-test-1",
        }
        cls.staff_headers = {
            "X-Gate-Token": EXPECTED_STAFF_GATE_TOKEN,
            "User-Agent": "Mozilla/5.0",
            "X-Actor-Name": "Kasiyer Elif",
            "X-Device-Id": "gm-win-test-1",
        }

    @classmethod
    def tearDownClass(cls):
        Database.reset_instance()
        if cls.test_db_path.exists():
            try:
                cls.test_db_path.unlink()
            except Exception:
                pass

    def setUp(self):
        failed_pin_attempts.clear()
        blocked_ips.clear()
        with self.db.get_connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO users (id, company_name, full_name, phone, email, password_hash, role)
                VALUES (1, 'Gallus Mama', 'Patron Birdal', '05550001122', 'patron@gallus.local', '', 'patron')
                """
            )
            for tbl in (
                "blind_stock_count_items",
                "blind_stock_counts",
                "bag_conversions",
                "approval_requests",
                "staff_sessions",
                "staff_accounts",
                "security_policies",
                "notification_preferences",
                "notification_events",
                "desktop_heartbeats",
                "hardware_events",
                "ai_product_movement_events",
                "credit_transactions",
                "sale_items",
                "sales",
                "credit_customers",
                "cash_movements",
                "cash_days",
            ):
                conn.execute(f"DELETE FROM {tbl}")
            conn.execute(
                """
                INSERT OR REPLACE INTO products (
                    id, user_id, category_id, name, barcode, purchase_price, sale_price,
                    stock_quantity, critical_stock_level, unit, is_active, synced_to_cloud
                ) VALUES
                    (901, 1, 1, 'Pro Plan Kapalı Çuval 15kg', '8690901', 1500.0, 2100.0, 10.0, 2.0, 'adet', 1, 1),
                    (902, 1, 1, 'Pro Plan Açık Mama (Kg)', '8690902', 100.0, 160.0, 8.5, 5.0, 'kg', 1, 1)
                """
            )
        cloud_db.open_cash_day(opening_amount=500.0, user_id=1, actor={"name": "Patron Birdal", "role": "patron"})

    def test_health_endpoint_lightweight_and_safe(self):
        res = self.client.get("/health")
        self.assertEqual(res.status_code, 200)
        js = res.get_json()
        self.assertTrue(js["ok"])
        self.assertEqual(js["status"], "ok")
        self.assertIn("version", js)
        self.assertNotIn("private_key", str(js))

    @patch("app.services.operations_security_service.send_push_to_all", return_value={"sent": 1, "failed": 0})
    def test_veresiye_admin_ledger_security_and_rbac(self, _mock_push):
        # 1. Create two customers
        r1 = self.client.post("/api/credit/customers", headers=self.patron_headers, json={"name": "Ahmet Demir", "phone": "05321112233"})
        c1 = r1.get_json()["customer"]["id"]
        r2 = self.client.post("/api/credit/customers", headers=self.patron_headers, json={"name": "Ahmet D.", "phone": "05321112233"})
        c2 = r2.get_json()["customer"]["id"]

        # 2. Staff MUST be blocked from editing customer / adjusting debt / archiving / merging
        for method, path, body in (
            ("PUT", f"/api/credit/customers/{c1}", {"name": "Hacked"}),
            ("POST", f"/api/credit/customers/{c1}/adjust", {"adjustment_type": "debt_writeoff", "amount": 50, "reason": "Silme denemesi"}),
            ("POST", f"/api/credit/customers/{c1}/archive", {"archive": True}),
            ("POST", "/api/credit/customers/merge", {"source_customer_id": c2, "target_customer_id": c1}),
        ):
            r_deny = self.client.open(path, method=method, headers=self.staff_headers, json=body)
            self.assertEqual(r_deny.status_code, 403, f"Staff must be denied on {method} {path}")

        # 3. Patron edits profile + sets overdue due_date & adds manual debt (300 TL) + discount (50 TL)
        r_upd = self.client.put(f"/api/credit/customers/{c1}", headers=self.patron_headers, json={"due_date": "2026-01-01", "note": "Sadık müşteri"})
        self.assertEqual(r_upd.status_code, 200)

        r_add = self.client.post(f"/api/credit/customers/{c1}/adjust", headers=self.patron_headers, json={
            "adjustment_type": "manual_debt", "amount": 300.0, "reason": "Devir borç girişi"
        })
        self.assertEqual(r_add.status_code, 200)
        self.assertEqual(r_add.get_json()["adjustment"]["new_balance"], 300.0)

        r_disc = self.client.post(f"/api/credit/customers/{c1}/adjust", headers=self.patron_headers, json={
            "adjustment_type": "discount", "amount": 50.0, "reason": "Patron iskontosu"
        })
        self.assertEqual(r_disc.status_code, 200)
        self.assertEqual(r_disc.get_json()["adjustment"]["new_balance"], 250.0)

        # CRITICAL: Debt adjustment must NOT affect cash register or product stock!
        cash_sm = cloud_db.get_cash_summary(user_id=1)
        self.assertEqual(cash_sm["expected_cash"], 500.0)
        self.assertEqual(cash_sm["credit_collections_cash"], 0.0)
        with self.db.get_connection() as conn:
            st = conn.execute("SELECT stock_quantity FROM products WHERE id = 901").fetchone()["stock_quantity"]
        self.assertEqual(st, 10.0)

        # 4. Duplicate collection prevention via idempotency_key
        r_col1 = self.client.post("/api/credit/collections", headers=self.staff_headers, json={
            "customer_id": c1, "amount": 100.0, "payment_method": "nakit", "idempotency_key": "col-idem-100"
        })
        self.assertEqual(r_col1.status_code, 200)
        r_col2 = self.client.post("/api/credit/collections", headers=self.staff_headers, json={
            "customer_id": c1, "amount": 100.0, "payment_method": "nakit", "idempotency_key": "col-idem-100"
        })
        self.assertEqual(r_col2.status_code, 200)
        self.assertTrue(r_col2.get_json()["collection"].get("deduplicated"))
        # Balance must be 250 - 100 = 150 (NOT 50!)
        detail = cloud_db.get_credit_customer_detail(c1, user_id=1)
        self.assertEqual(detail["customer"]["balance"], 150.0)
        # Cash collection must be 100 TL (expected cash = 500 + 100 = 600)
        self.assertEqual(cloud_db.get_cash_summary(user_id=1)["expected_cash"], 600.0)

        # 5. Merge c2 (with 75 TL debt) into c1 -> c1 becomes 225 TL, c2 archived without deletion
        self.client.post(f"/api/credit/customers/{c2}/adjust", headers=self.patron_headers, json={
            "adjustment_type": "manual_debt", "amount": 75.0, "reason": "Eski hesap bakiyesi"
        })
        r_merge = self.client.post("/api/credit/customers/merge", headers=self.patron_headers, json={
            "source_customer_id": c2, "target_customer_id": c1, "reason": "Çift kayıt birleştirme"
        })
        self.assertEqual(r_merge.status_code, 200)
        self.assertEqual(r_merge.get_json()["merge"]["new_target_balance"], 225.0)

        # 6. Admin summary + WhatsApp reminder + CSV export
        r_sum = self.client.get("/api/credit/reports/summary?filter=overdue", headers=self.patron_headers)
        self.assertEqual(r_sum.status_code, 200)
        sjs = r_sum.get_json()
        self.assertEqual(sjs["summary"]["overdue_count"], 1)
        self.assertEqual(sjs["summary"]["today_collections"], 100.0)

        r_wa = self.client.get(f"/api/credit/customers/{c1}/whatsapp-message", headers=self.patron_headers)
        self.assertEqual(r_wa.status_code, 200)
        wa = r_wa.get_json()["whatsapp"]
        self.assertFalse(wa["auto_send"])
        self.assertTrue(wa["wa_url"].startswith("https://wa.me/905321112233?text="))
        self.assertIn("Gallus Mama", wa["message"])

        r_csv = self.client.get("/api/credit/reports/export", headers=self.patron_headers)
        self.assertEqual(r_csv.status_code, 200)
        self.assertIn("Ahmet Demir", r_csv.get_data(as_text=True))

    @patch("app.services.operations_security_service.send_push_to_all", return_value={"sent": 1, "failed": 0})
    def test_blind_stock_count_and_bag_conversion(self, _mock_push):
        # 1. Staff must NOT receive expected_stock in blind mode
        r_staff = self.client.get("/api/stock-counts/products?mode=full", headers=self.staff_headers)
        self.assertEqual(r_staff.status_code, 200)
        prods = r_staff.get_json()["products"]
        self.assertTrue(len(prods) >= 2)
        for p in prods:
            self.assertNotIn("expected_stock", p)
            self.assertNotIn("stock_quantity", p)

        # 2. Staff submits blind count: product 901 counted as 8 (expected 10 -> diff -2), product 902 NOT COUNTED (None)
        r_sub = self.client.post("/api/stock-counts/submit", headers=self.staff_headers, json={
            "mode": "full",
            "items": [
                {"product_id": 901, "counted_stock": 8},
                {"product_id": 902, "counted_stock": None},
            ],
            "notes": "Akşam kör sayımı",
        })
        self.assertEqual(r_sub.status_code, 200)
        sub_res = r_sub.get_json()["result"]
        self.assertEqual(sub_res["counted_items"], 1)
        self.assertEqual(sub_res["not_counted_items"], 1)
        self.assertNotIn("discrepancy_count", sub_res)

        # Real stock must NOT be overwritten automatically!
        with self.db.get_connection() as conn:
            self.assertEqual(conn.execute("SELECT stock_quantity FROM products WHERE id = 901").fetchone()["stock_quantity"], 10.0)
            self.assertEqual(conn.execute("SELECT stock_quantity FROM products WHERE id = 902").fetchone()["stock_quantity"], 8.5)

        # 3. Patron views full details: expected, counted, diff, TL value, not_counted preserved
        cid = sub_res["id"]
        self.assertEqual(self.client.get(f"/api/stock-counts/{cid}", headers=self.staff_headers).status_code, 403)
        r_det = self.client.get(f"/api/stock-counts/{cid}", headers=self.patron_headers)
        self.assertEqual(r_det.status_code, 200)
        items = {it["product_id"]: it for it in r_det.get_json()["items"]}
        self.assertEqual(items[901]["item_status"], "discrepancy")
        self.assertEqual(items[901]["diff_qty"], -2.0)
        self.assertEqual(items[901]["diff_value_tl"], -3000.0)
        self.assertEqual(items[902]["item_status"], "not_counted")
        self.assertIsNone(items[902]["counted_stock"])

        # 4. Patron approves stock adjustment for 901 -> stock updates to 8.0
        r_res = self.client.post(f"/api/stock-counts/{cid}/resolve", headers=self.patron_headers, json={
            "item_id": items[901]["id"], "action": "approve_adjust", "note": "Patron sayımı teyit etti"
        })
        self.assertEqual(r_res.status_code, 200)
        with self.db.get_connection() as conn:
            self.assertEqual(conn.execute("SELECT stock_quantity FROM products WHERE id = 901").fetchone()["stock_quantity"], 8.0)

        # 5. Closed bag -> open kg mama conversion (open 2 bags of 15kg -> 901: 8->6, 902: 8.5->38.5)
        r_conv = self.client.post("/api/products/bag-conversion", headers=self.staff_headers, json={
            "closed_product_id": 901, "open_product_id": 902, "bags_opened": 2, "kg_per_bag": 15, "note": "Açık kovaya aktarıldı"
        })
        self.assertEqual(r_conv.status_code, 200)
        conv = r_conv.get_json()["conversion"]
        self.assertEqual(conv["new_closed_stock"], 6.0)
        self.assertEqual(conv["new_open_stock"], 38.5)

    @patch("app.services.operations_security_service.send_push_to_all", return_value={"sent": 1, "failed": 0})
    def test_staff_accounts_approvals_notifications_heartbeat_and_ai_schema(self, mock_push):
        # 1. Create personal staff account & disable shared staff PIN
        r_st = self.client.post("/api/staff/accounts", headers=self.patron_headers, json={
            "full_name": "Zeynep Kasiyer", "username": "zeynep", "pin": "7788", "role": "calisan"
        })
        self.assertEqual(r_st.status_code, 200)
        self.client.post("/api/staff/accounts", headers=self.patron_headers, json={"disallow_shared_staff_login": True})

        # Shared STAFF_PIN must now be rejected (403)
        r_shared = self.client.post("/api/gate/verify", headers={"User-Agent": "Mozilla/5.0"}, json={"pin": STAFF_PIN})
        self.assertEqual(r_shared.status_code, 403)

        # Personal PIN works!
        r_pers = self.client.post("/api/gate/verify", headers={"User-Agent": "Mozilla/5.0"}, json={"pin": "7788"})
        self.assertEqual(r_pers.status_code, 200)
        self.assertEqual(r_pers.get_json()["actor_name"], "Zeynep Kasiyer")

        # 2. Remote approval workflow
        r_req = self.client.post("/api/approvals", headers=self.staff_headers, json={
            "action_type": "sale_return", "entity_type": "sale", "entity_id": "42",
            "title": "42 No'lu Satış İadesi", "reason": "Müşteri yanlış mama almış"
        })
        self.assertEqual(r_req.status_code, 200)
        apr_id = r_req.get_json()["approval"]["id"]
        # Staff cannot approve own request
        self.assertEqual(
            self.client.post(f"/api/approvals/{apr_id}/decide", headers=self.staff_headers, json={"decision": "approved"}).status_code,
            403,
        )
        # Patron approves remotely
        r_dec = self.client.post(f"/api/approvals/{apr_id}/decide", headers=self.patron_headers, json={"decision": "approved", "note": "Onaylandı"})
        self.assertEqual(r_dec.status_code, 200)
        self.assertEqual(r_dec.get_json()["approval"]["status"], "approved")

        # 3. Notification preference toggle & UUID deduplication
        self.client.post("/api/notifications/preferences", headers=self.patron_headers, json={"preferences": {"credit_sale": True}})
        r_n1 = self.client.post("/api/notifications/dispatch", headers=self.patron_headers, json={
            "event_uuid": "evt-unique-001", "event_type": "credit_sale", "title": "Veresiye", "body": "Test"
        })
        self.assertFalse(r_n1.get_json()["deduplicated"])
        r_n2 = self.client.post("/api/notifications/dispatch", headers=self.patron_headers, json={
            "event_uuid": "evt-unique-001", "event_type": "credit_sale", "title": "Veresiye", "body": "Test"
        })
        self.assertTrue(r_n2.get_json()["deduplicated"])

        # 4. Desktop Heartbeat & Status
        r_hb = self.client.post("/api/desktop/heartbeat", headers=self.patron_headers, json={
            "device_id": "gm-shop-pc-1", "hostname": "GALLUS-KASA", "app_version": "1.0.0", "pending_queue_count": 0
        })
        self.assertEqual(r_hb.status_code, 200)
        r_ds = self.client.get("/api/desktop/status", headers=self.patron_headers)
        self.assertEqual(r_ds.get_json()["primary_device"]["connection_state"], "online")

        # 5. AI Vision schema: ignore walking, accept low-confidence shelf pickup without changing stock
        r_walk = self.client.post("/api/ai/product-movements", headers=self.patron_headers, json={"movement_type": "human_walking"})
        self.assertTrue(r_walk.get_json()["event"]["ignored"])
        r_pick = self.client.post("/api/ai/product-movements", headers=self.patron_headers, json={
            "movement_type": "product_taken_from_shelf", "camera_id": "tapo-1", "shelf_zone_id": "raf-1", "confidence_score": 0.55
        })
        self.assertEqual(r_pick.get_json()["event"]["admin_review_status"], "needs_review_low_confidence")

        # 6. Audit CSV export
        r_acsv = self.client.get("/api/audit-logs/export", headers=self.patron_headers)
        self.assertEqual(r_acsv.status_code, 200)
        self.assertIn("APPROVAL_APPROVED", r_acsv.get_data(as_text=True))

    def test_push_test_isolation_dedup_coalescing_and_distinct_sales(self):
        from app.services import push_service

        push_service.clear_mock_push_log()

        # 1. In test env, real push MUST be blocked and captured in mock log without sending to real devices
        res_block = push_service.send_push_to_all(
            "Test Satış", "Gerçek cihaza gitmemeli", event_id="test-sale-iso-1"
        )
        self.assertTrue(res_block.get("mocked"))
        self.assertEqual(res_block.get("sent"), 0)

        # 2. Same event_id MUST be deduplicated (retry / restart safety)
        res_dup = push_service.send_push_to_all(
            "Test Satış", "Gerçek cihaza gitmemeli", event_id="test-sale-iso-1"
        )
        self.assertTrue(res_dup.get("deduplicated"))

        # 3. Two distinct sales MUST NOT accidentally block each other
        r_s1 = push_service.send_push_to_all("Satış #1", "100 TL", event_id="sale:1:101")
        r_s2 = push_service.send_push_to_all("Satış #2", "100 TL", event_id="sale:1:102")
        self.assertTrue(r_s1.get("mocked"))
        self.assertTrue(r_s2.get("mocked"))
        self.assertFalse(r_s1.get("deduplicated", False))
        self.assertFalse(r_s2.get("deduplicated", False))

        # 4. Repeated camera disconnect alerts MUST coalesce within window
        r_c1 = push_service.send_push_to_all(
            "Kamera Koptu", "Tapo C200", event_id="cam-1", coalesce_key="cam:tapo-1", coalesce_window_sec=300
        )
        r_c2 = push_service.send_push_to_all(
            "Kamera Koptu", "Tapo C200", event_id="cam-2", coalesce_key="cam:tapo-1", coalesce_window_sec=300
        )
        self.assertFalse(r_c1.get("coalesced", False))
        self.assertTrue(r_c2.get("coalesced", False))

        # 5. Health and Heartbeat requests MUST generate ZERO notifications
        before_cnt = len(push_service.get_mock_push_log())
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.client.post("/api/desktop/heartbeat", headers=self.patron_headers, json={"device_id": "hb-1"}).status_code, 200)
        self.assertEqual(len(push_service.get_mock_push_log()), before_cnt)

        # 6. Test-flagged events on /api/notifications/dispatch are blocked from production queue
        r_tst = self.client.post("/api/notifications/dispatch", headers=self.patron_headers, json={
            "event_uuid": "test-flag-evt-1", "event_type": "credit_sale", "title": "Test", "body": "Test", "is_test": True
        })
        self.assertTrue(r_tst.get_json().get("blocked_test_event"))

        # 7. Health endpoint includes version 1.0.6 and git_commit field
        h_js = self.client.get("/health").get_json()
        self.assertEqual(h_js["version"], "1.0.6")
        self.assertIn("git_commit", h_js)

    def test_daily_ddmmss_receipt_numbers_and_test_firebase_guard(self):
        from app.services.printer_service import render_receipt_image
        from app.services.receipt_service import backfill_missing_receipt_numbers

        # 1. Firebase MUST NOT auto-connect in test environment even without explicit disable env var
        orig_disable = os.environ.pop("GALLUS_DISABLE_FIREBASE_AUTO_INIT", None)
        try:
            cloud_db.firestore_db = None
            self.assertFalse(cloud_db.ensure_firebase())
        finally:
            if orig_disable is not None:
                os.environ["GALLUS_DISABLE_FIREBASE_AUTO_INIT"] = orig_disable

        # 2. Daily sequential receipt numbers on 2026-12-14 -> 141201, 141202, 141203
        self.client.post("/api/cash-day/open", headers=self.patron_headers, json={"business_date": "2026-12-14", "opening_amount": 0})
        item_payload = [{"product_id": 901, "product_name": "Kedi Maması 15kg", "barcode": "8690901", "unit_price": 1500.0, "quantity": 1, "subtotal": 1500.0, "unit": "adet"}]
        r1 = self.client.post("/api/sales", headers=self.patron_headers, json={
            "items": item_payload, "payment_method": "nakit", "sold_at": "2026-12-14 10:00:00", "idempotency_key": "rno-1"
        })
        self.assertEqual(r1.status_code, 200)
        j1 = r1.get_json()
        self.assertEqual(j1["receipt_no"], "141201")

        r2 = self.client.post("/api/sales", headers=self.patron_headers, json={
            "items": item_payload, "payment_method": "kart", "sold_at": "2026-12-14 10:15:00", "idempotency_key": "rno-2"
        })
        self.assertEqual(r2.status_code, 200)
        j2 = r2.get_json()
        self.assertEqual(j2["receipt_no"], "141202")

        # 3. Cancel receipt 141202 -> next sale on same day MUST be 141203 (never reuse cancelled number)
        r_canc = self.client.post(f"/api/sales/{j2['sale_id']}/cancel", headers=self.patron_headers, json={
            "cancel_reason": "Hatalı işlem", "cancel_note": "test"
        })
        self.assertEqual(r_canc.status_code, 200)

        r3 = self.client.post("/api/sales", headers=self.patron_headers, json={
            "items": item_payload, "payment_method": "nakit", "sold_at": "2026-12-14 11:00:00", "idempotency_key": "rno-3"
        })
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(r3.get_json()["receipt_no"], "141203")

        # 4. Next day (2026-12-15) and single-digit day/month (2027-01-05) reset cleanly
        self.client.post("/api/cash-day/open", headers=self.patron_headers, json={"business_date": "2026-12-15", "opening_amount": 0})
        r_next = self.client.post("/api/sales", headers=self.patron_headers, json={
            "items": item_payload, "payment_method": "nakit", "sold_at": "2026-12-15 09:00:00", "idempotency_key": "rno-4"
        })
        self.assertEqual(r_next.status_code, 200)
        self.assertEqual(r_next.get_json()["receipt_no"], "151201")

        self.client.post("/api/cash-day/open", headers=self.patron_headers, json={"business_date": "2027-01-05", "opening_amount": 0})
        r_jan = self.client.post("/api/sales", headers=self.patron_headers, json={
            "items": item_payload, "payment_method": "nakit", "sold_at": "2027-01-05 09:00:00", "idempotency_key": "rno-5"
        })
        self.assertEqual(r_jan.status_code, 200)
        self.assertEqual(r_jan.get_json()["receipt_no"], "050101")

        # 5. Historical backfill populates NULL receipt_no without overwriting existing ones
        with self.db.get_connection() as conn:
            conn.execute(
                "INSERT INTO sales (user_id, total_amount, item_count, sold_at, note, channel, payment_method, status, synced_to_cloud) VALUES (1, 100, 1, '2026-12-13 09:00:00', 'eski1', 'magaza', 'nakit', 'active', 1)"
            )
            conn.execute(
                "INSERT INTO sales (user_id, total_amount, item_count, sold_at, note, channel, payment_method, status, synced_to_cloud) VALUES (1, 200, 1, '2026-12-13 10:00:00', 'eski2', 'magaza', 'nakit', 'active', 1)"
            )
            bf_count = backfill_missing_receipt_numbers(conn)
            self.assertEqual(bf_count, 2)
            bf_rows = conn.execute(
                "SELECT receipt_no FROM sales WHERE substr(sold_at, 1, 10) = '2026-12-13' ORDER BY sold_at ASC"
            ).fetchall()
            self.assertEqual([r["receipt_no"] for r in bf_rows], ["131201", "131202"])

        # 6. Thermal receipt image renderer accepts receipt_no cleanly
        img = render_receipt_image({
            "sale_id": j1["sale_id"],
            "receipt_no": "141201",
            "sold_at": "2026-12-14 10:00:00",
            "channel": "magaza",
            "total_amount": 1500.0,
            "items": item_payload,
        })
        self.assertGreater(img.width, 100)
        self.assertGreater(img.height, 100)

    def test_spark_recent_hydration_lazy_history_and_quota_guard(self):
        """Spark plan kota koruması: açılışta sadece son günler çekilmeli, eski geçmiş sadece
        kullanıcı eski tarih aralığına baktığında 1 kez isteğe bağlı çekilmeli, 429 anında devre kesici devreye girmeli."""
        class FakeDoc:
            def __init__(self, doc_id, data):
                self.id = doc_id
                self._data = data
                self.exists = True

            def to_dict(self):
                return dict(self._data)

        class FakeQuery:
            def __init__(self, name, docs, read_log, filters=None, order_field=None, desc=False, lim=None):
                self.name = name
                self.docs = docs
                self.read_log = read_log
                self.filters = list(filters or [])
                self.order_field = order_field
                self.desc = desc
                self.lim = lim

            def where(self, field, op, val):
                return FakeQuery(self.name, self.docs, self.read_log, self.filters + [(field, op, val)], self.order_field, self.desc, self.lim)

            def order_by(self, field, direction="ASCENDING"):
                return FakeQuery(self.name, self.docs, self.read_log, self.filters, field, str(direction).upper() == "DESCENDING", self.lim)

            def limit(self, n):
                return FakeQuery(self.name, self.docs, self.read_log, self.filters, self.order_field, self.desc, n)

            def document(self, doc_id):
                class FakeDocRef:
                    def get(_s):
                        for d in self.docs:
                            if d.id == doc_id:
                                return d
                        m = FakeDoc(doc_id, {})
                        m.exists = False
                        return m
                return FakeDocRef()

            def stream(self):
                res = []
                for d in self.docs:
                    data = d.to_dict()
                    ok = True
                    for f, op, val in self.filters:
                        cur = str(data.get(f) or "")
                        if op == ">=" and not (cur >= str(val)):
                            ok = False
                        elif op == "<=" and not (cur <= str(val)):
                            ok = False
                    if ok:
                        res.append(d)
                if self.order_field:
                    res.sort(key=lambda x: x.to_dict().get(self.order_field) or 0, reverse=self.desc)
                if self.lim is not None:
                    res = res[:self.lim]
                self.read_log.append((self.name, list(self.filters), len(res)))
                return iter(res)

        class FakeFirestore:
            def __init__(self, collections_map):
                self.collections_map = collections_map
                self.read_log = []

            def collection(self, name):
                return FakeQuery(name, self.collections_map.get(name, []), self.read_log)

        from app.config import get_turkey_now_str
        today = get_turkey_now_str("%Y-%m-%d")
        old_day = "2025-11-10"

        fake_db = FakeFirestore({
            "products": [
                FakeDoc("u1_p950", {"id": 950, "user_id": 1, "category_id": 1, "name": "Spark Test Mama", "barcode": "8699950", "purchase_price": 100, "sale_price": 150, "stock_quantity": 20, "unit": "adet", "is_active": 1}),
            ],
            "sales": [
                FakeDoc("u1_s5001", {"id": 5001, "user_id": 1, "total_amount": 150.0, "item_count": 1, "sold_at": f"{today} 10:00:00", "status": "active", "items": []}),
                FakeDoc("u1_s1001", {"id": 1001, "user_id": 1, "total_amount": 999.0, "item_count": 1, "sold_at": f"{old_day} 10:00:00", "status": "active", "items": []}),
            ],
        })

        orig_fb = cloud_db.firestore_db
        orig_quota = cloud_db._firebase_quota_blocked_until
        orig_since = cloud_db._hydrated_sales_since
        orig_full = cloud_db._full_sales_archive_hydrated
        orig_ranges = set(cloud_db._pulled_sales_ranges)
        try:
            cloud_db.firestore_db = fake_db
            cloud_db._firebase_quota_blocked_until = 0.0
            cloud_db._full_sales_archive_hydrated = False
            cloud_db._pulled_sales_ranges.clear()

            # 1. Startup hydration (recent_only=True) MUST ONLY pull recent sales, NOT 2025-11-10 archive!
            cloud_db.pull_all_from_firebase(user_id=1, recent_only=True)
            with self.db.get_connection() as conn:
                ids_after_boot = {r["id"] for r in conn.execute("SELECT id FROM sales WHERE id IN (1001, 5001)").fetchall()}
            self.assertIn(5001, ids_after_boot)
            self.assertNotIn(1001, ids_after_boot, "Old archived sale MUST NOT be pulled during startup hydration")

            # 2. Querying today's sales MUST trigger ZERO extra Firestore reads
            reads_before_today = len(fake_db.read_log)
            cloud_db.get_sales_history(user_id=1, start_date=today, end_date=today)
            self.assertEqual(len(fake_db.read_log), reads_before_today, "Today sales must come 100% from SQLite (0 Firestore reads)")

            # 3. Querying old date (2025-11-10) lazily pulls ONLY that range once, then caches it!
            old_sales = cloud_db.get_sales_history(user_id=1, start_date=old_day, end_date=old_day)
            self.assertTrue(any(s["id"] == 1001 for s in old_sales))
            reads_after_old_first = len(fake_db.read_log)
            self.assertGreater(reads_after_old_first, reads_before_today)

            # Second query for same old date MUST cost 0 Firestore reads (cached!)
            cloud_db.get_sales_history(user_id=1, start_date=old_day, end_date=old_day)
            self.assertEqual(len(fake_db.read_log), reads_after_old_first, "Cached old date range must cost 0 extra Firestore reads")

            # 4. 429 quota circuit breaker blocks subsequent pulls immediately
            self.assertTrue(cloud_db._record_quota_if_needed(RuntimeError("429 Quota exceeded.")))
            self.assertTrue(cloud_db._is_quota_blocked())
            reads_before_blocked = len(fake_db.read_log)
            self.assertEqual(cloud_db.pull_all_from_firebase(user_id=1, recent_only=True), 0)
            self.assertEqual(len(fake_db.read_log), reads_before_blocked)
        finally:
            cloud_db.firestore_db = orig_fb
            cloud_db._firebase_quota_blocked_until = orig_quota
            cloud_db._hydrated_sales_since = orig_since
            cloud_db._full_sales_archive_hydrated = orig_full
            cloud_db._pulled_sales_ranges = orig_ranges


if __name__ == "__main__":
    unittest.main()
