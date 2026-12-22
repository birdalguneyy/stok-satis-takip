from datetime import date, timedelta
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from app.config import get_turkey_now_str
from app.database.connection import Database
from app.database.migrations import run_migrations
from app.services.egg_utils import infer_egg_pack_count, money_kurus
from app.services.finance_control_service import FinanceControlService, split_sale_payments
from app.web.web_server import EXPECTED_GATE_TOKEN, EXPECTED_STAFF_GATE_TOKEN, app, cloud_db


class ReportingCenterTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database.reset_instance(Path(directory.name) / "reporting.db")
        self.addCleanup(Database.reset_instance)
        run_migrations()
        self.enterContext(patch.object(cloud_db, "db", self.db))
        self.client = app.test_client()
        self.patron = {"X-Gate-Token": EXPECTED_GATE_TOKEN, "User-Agent": "Mozilla/5.0"}
        self.staff = {"X-Gate-Token": EXPECTED_STAFF_GATE_TOKEN, "User-Agent": "Mozilla/5.0"}
        self.today = get_turkey_now_str("%Y-%m-%d")
        self.service = FinanceControlService(cloud_db)
        with self.db.get_connection() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO users (id, company_name, full_name, phone, email, password_hash, role)
                   VALUES (1,'Gallus','Yönetici','05551112233','report@test.local','','patron')"""
            )

    def get(self, path):
        response = self.client.get(f"/api/reporting/{path}", headers=self.patron)
        self.assertEqual(response.status_code, 200, response.get_json(silent=True))
        return response

    def test_real_close_routes_preserve_all_archives_and_compare_revised_values(self):
        status = self.client.post("/api/cash-day/open", json={"opening_amount": 100}, headers=self.patron)
        self.assertEqual(status.status_code, 200, status.get_json())
        with self.db.get_connection() as conn:
            sale_id = conn.execute(
                """INSERT INTO sales (user_id, sold_at, total_amount, item_count, payment_method, created_by)
                   VALUES (1, ?, 40, 1, 'nakit', 'Çalışan')""", (f"{self.today} 00:00:01",)
            ).lastrowid
        midday = self.client.post("/api/cash-day/midday/close", headers=self.staff, json={
            "counted_cash": 140, "lower_drawer_cash": 100, "upper_drawer_cash": 40, "entered_pos_total": 0, "closing_note": "Öğle sayımı",
        })
        self.assertEqual(midday.status_code, 200, midday.get_json())
        close = self.client.post("/api/cash-day/close", headers=self.staff, json={
            "counted_cash": 140, "entered_pos_total": 0, "closing_note": "Akşam sayımı",
        })
        self.assertEqual(close.status_code, 200, close.get_json())
        archive = self.get("shifts").get_json()["reports"]
        self.assertEqual({row["report_type"] for row in archive}, {"midday", "day_close"})
        report = next(row for row in archive if row["report_type"] == "midday")
        with self.assertRaises(sqlite3.IntegrityError), self.db.get_connection() as conn:
            conn.execute("UPDATE shift_reports SET total_revenue=0 WHERE id=?", (report["id"],))
        with self.db.get_connection() as conn:
            conn.execute("UPDATE sales SET total_amount=50, edited_at=? WHERE id=?",
                         (f"{self.today} 23:59:59", sale_id))
        detail = self.get(f'detail/shift_report/{report["id"]}').get_json()
        self.assertEqual(detail["report"]["expected_cash"], 140)
        self.assertEqual(detail["live"]["expected_cash"], 150)
        self.assertEqual(detail["live"]["cash_diff"], -10)
        self.assertEqual(detail["diffs"]["total_revenue"]["diff"], 10)
        self.assertEqual(detail["snapshot"]["transactions"]["sales"][0]["total_amount"], 40)
        compare = self.get(f"compare?date={self.today}").get_json()
        self.assertEqual(compare["full"]["revenue"], 50)
        self.assertEqual(compare["morning"]["revenue"] + compare["afternoon"]["revenue"], 50)

    def test_egg_cash_and_credit_math(self):
        self.assertEqual(money_kurus("1.005"), 101)
        self.assertEqual(infer_egg_pack_count(name="Yumurta 15’li koli")[1], 15)
        self.assertEqual(split_sale_payments({
            "total_amount": 30, "payment_method": "karma", "paid_cash_amount": 10, "paid_iban_amount": 20
        })["cash_effect_k"], 1000)
        sales = [{
            "id": 8, "payment_method": "veresiye", "total_amount": 300,
            "items": [{"quantity": 30, "egg_pack_count_snapshot": 30, "unit_cost": 3, "subtotal": 280},
                      {"quantity": 1, "egg_pack_count_snapshot": 10, "unit_cost": None, "subtotal": 20}],
        }, {"id": 9, "status": "cancelled", "payment_method": "nakit", "total_amount": 99}]
        metrics = self.service.compute_metrics({
            "sales": sales,
            "credits": [
                {"tx_type": "tahsilat", "amount_kurus": 2000, "payment_method": "nakit"},
                {"tx_type": "tahsilat", "amount_kurus": 5000, "payment_method": "havale"},
            ],
            "expenses": [{"amount": 5, "payment_method": "nakit"}, {"amount": 7, "payment_method": "kart"}],
            "movements": [{"amount": 10, "movement_type": "kasa_cikis", "category": "patron_cekis"}],
            "refunds": [],
            "cash_days": [{"opening_amount": 100, "counted_cash": 106}],
        })
        self.assertEqual(metrics["egg"]["pieces"], 910)
        self.assertEqual(metrics["egg"]["koli_display"], "30,33")
        self.assertEqual(metrics["egg"]["parts_label"], "30 tam koli + 10 adet")
        self.assertEqual(metrics["expected_cash"], 105)
        self.assertEqual(metrics["cash_diff"], 1)
        self.assertEqual(metrics["revenue"], 300)
        self.assertIsNone(metrics["gross_profit"])

    def test_archive_loads_sales_eggs_and_expenses_before_rendering(self):
        old_day = (date.fromisoformat(self.today) - timedelta(days=120)).isoformat()

        def load_archive(**options):
            self.assertTrue(options["include_archive"])
            with self.db.get_connection() as conn:
                conn.execute(
                    """INSERT OR IGNORE INTO sales (id,user_id,total_amount,item_count,sold_at)
                       VALUES (778,1,150,1,?)""", (old_day + " 12:00:00",),
                )
                conn.execute("INSERT OR IGNORE INTO categories (id,user_id,name) VALUES (779,1,'Yumurta')")
                conn.execute(
                    """INSERT OR IGNORE INTO products
                       (id,user_id,category_id,name,barcode,purchase_price,sale_price)
                       VALUES (779,1,779,'Yumurta 20li','ARCH779',20,50)"""
                )
                conn.execute(
                    """INSERT OR IGNORE INTO sale_items (id,sale_id,product_id,product_name,barcode,unit_price,quantity,subtotal)
                       VALUES (780,778,779,'Yumurta 20li','ARCH779',50,3,150)"""
                )

        def load_expenses(**options):
            self.assertEqual(options["start_date"], "0001-01-01")
            with self.db.get_connection() as conn:
                conn.execute(
                    """INSERT OR IGNORE INTO expenses (id,user_id,title,amount,expense_date)
                       VALUES (781,1,'Su',30,?)""", (old_day,),
                )

        with patch.object(cloud_db, "ensure_sales_range_hydrated", side_effect=load_archive), patch.object(
            cloud_db, "ensure_expenses_range_hydrated", side_effect=load_expenses,
        ):
            data = self.get("ledger?preset=all").get_json()
            charts = self.get("charts?preset=all").get_json()
        self.assertEqual(data["metrics"]["revenue"], 150)
        self.assertEqual(data["metrics"]["egg"]["pieces"], 60)
        self.assertEqual(data["metrics"]["total_expenses"], 30)
        old = next(row for row in charts["daily"] if row["date"] == old_day)
        self.assertEqual((old["revenue"], old["egg_koli"], old["expense"]), (150, 2, 30))

    def test_patron_can_edit_withdrawal_and_audit_preserves_previous_amount(self):
        with self.db.get_connection() as conn:
            withdrawal = conn.execute(
                """INSERT INTO cash_movements (user_id,movement_type,category,amount,description,movement_date,status)
                   VALUES (1,'kasa_cikis','patron_cekis',40,'Nakit alımı',?,'active')""",
                (self.today + " 09:00:00",),
            ).lastrowid
        url = f"/api/cash-movements/{withdrawal}"
        edit = {"amount": 25, "description": "Kasadan alınan tutar", "reason": "Sayım düzeltmesi"}
        self.assertEqual(self.client.put(url, json=edit, headers=self.staff).status_code, 403)
        response = self.client.put(url, json=edit, headers=self.patron)
        self.assertEqual(response.status_code, 200, response.get_json())
        data = self.get("ledger?tx_type=patron").get_json()
        self.assertEqual(data["metrics"]["patron_withdrawals"], 25)
        self.assertEqual(data["rows"][0]["cash_effect"], -25)
        with self.db.get_connection() as conn:
            audit = conn.execute("SELECT * FROM audit_logs WHERE action='PATRON_CASH_WITHDRAW_EDIT'").fetchone()
        self.assertEqual(json.loads(audit["old_value"])["amount"], 40)
        self.assertEqual(json.loads(audit["new_value"])["cash_effect_delta"], 15)

    def test_daily_pc_archive_does_not_hydrate_or_allow_staff(self):
        path = f"/api/reporting/daily-pc-archive?date={self.today}"
        with patch.object(cloud_db, "firestore_db", None), patch.object(
            cloud_db, "ensure_sales_range_hydrated"
        ) as cloud_read:
            self.assertEqual(self.client.get(path, headers=self.staff).status_code, 403)
            data = self.get(path.replace("/api/reporting/", "")).get_json()
            cloud_read.assert_not_called()
        self.assertEqual(data["date"], self.today)
        self.assertFalse(any(row["type"] == "sale" for row in data["rows"]))

    def test_report_endpoints_check_role_and_return_valid_formats(self):
        for endpoint in ("overview", "charts", "ledger", "cash", "products", "eggs", "staff", "shifts",
                         "detail/sale/1", "export/sales/csv", "export/sales/xlsx", "export/sales/print"):
            denied = self.client.get(f"/api/reporting/{endpoint}", headers=self.staff)
            self.assertEqual(denied.status_code, 403, endpoint)
        for endpoint in ("overview", "charts", "ledger", "cash", "products", "eggs", "staff", "shifts"):
            result = self.get(endpoint + "?start_time=09%3A00&end_time=10%3A00")
            self.assertIn("no-store", result.headers["Cache-Control"])
        csv = self.get("export/sales/csv")
        self.assertTrue(csv.data.startswith(b"\xef\xbb\xbf"))
        xlsx = self.get("export/sales/xlsx")
        with ZipFile(BytesIO(xlsx.data)) as workbook:
            self.assertIn("xl/worksheets/sheet1.xml", workbook.namelist())
            self.assertIsNone(workbook.testzip())
        self.assertIn(b"@page", self.get("export/sales/print").data)


if __name__ == "__main__":
    unittest.main()
