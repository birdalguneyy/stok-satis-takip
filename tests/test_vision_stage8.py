"""Aşama 7B + 8 testleri: çalışan yüz kaydı ve tarafsız çalışan performans raporları."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np

from app.vision import CustomerFaceVault, StaffPerformanceReporter


class VisionStage8Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="gallus_vision_s8_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_staff_face_enrollment_and_customer_separation(self) -> None:
        rng = np.random.default_rng(123)
        emb_staff = rng.normal(size=128).astype(np.float32)
        emb_cust = -emb_staff

        # Yayın modunda bile çalışan kaydı test/operasyon ayrımı için çalışır
        vault = CustomerFaceVault(self.tmpdir, require_explicit_consent=False)
        res_s = vault.enroll_staff_embedding(
            staff_id="staff_01",
            display_name="Ayşe",
            embedding=emb_staff,
            role="kasiyer",
        )
        self.assertTrue(res_s["ok"])
        self.assertEqual(res_s["profile_type"], "staff")

        res_c = vault.enroll_embedding(
            customer_id="cust_01",
            display_name="Mehmet",
            embedding=emb_cust,
            profile_type="customer",
            consent_given=False,
        )
        self.assertTrue(res_c["ok"])

        hit_s = vault.match_embedding(emb_staff + rng.normal(scale=0.04, size=128).astype(np.float32))
        self.assertIsNotNone(hit_s)
        self.assertEqual(hit_s["profile_type"], "staff")
        self.assertEqual(hit_s["display_name"], "Ayşe")

        self.assertEqual(len(vault.list_profiles(profile_type="staff")), 1)
        self.assertEqual(len(vault.list_profiles(profile_type="customer")), 1)

    def test_staff_performance_report_metrics_and_no_penalties(self) -> None:
        db_path = self.tmpdir / "test_sales.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE sales (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                total_amount REAL,
                sold_at TEXT,
                status TEXT,
                channel TEXT,
                created_by TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO sales (total_amount, sold_at, status, channel, created_by) VALUES (?, ?, ?, ?, ?)",
            [
                (150.0, "2026-12-29 10:05:00", "active", "magaza", "Ayşe"),
                (300.0, "2026-12-29 10:20:00", "active", "magaza", "Ayşe"),
                (200.0, "2026-12-29 10:30:00", "cancelled", "magaza", "Ayşe"),
                (180.0, "2026-12-29 11:00:00", "active", "magaza", "Ali"),
            ],
        )
        conn.commit()
        conn.close()

        alerts = [
            {"created_at": "2026-12-29 10:15:00", "resolved_by": "Ayşe", "status": "receipt_verified"},
            {"created_at": "2026-12-29 10:40:00", "resolved_by": "Ayşe", "status": "false_alarm"},
        ]

        reporter = StaffPerformanceReporter()
        reporter.record_customer_wait(cashier_name="Ayşe", wait_sec=12.0, recorded_at="2026-12-29T10:04:00+03:00")
        reporter.record_customer_wait(cashier_name="Ayşe", wait_sec=28.0, recorded_at="2026-12-29T10:19:00+03:00")
        reporter.record_customer_wait(cashier_name="Ali", wait_sec=15.0, recorded_at="2026-12-29T10:59:00+03:00")

        report = reporter.build_report_from_sqlite(db_path, alerts=alerts, date_filter="2026-12-29")
        self.assertFalse(report["uses_face_for_attendance"])
        self.assertFalse(report["automated_penalty_or_scoring"])
        self.assertEqual(report["staff_count"], 2)

        by_name = {row["staff_name"]: row for row in report["staff"]}
        self.assertEqual(by_name["Ayşe"]["sales_count"], 2)
        self.assertAlmostEqual(by_name["Ayşe"]["total_sales_amount"], 450.0)
        self.assertEqual(by_name["Ayşe"]["receipt_check_alert_count"], 2)
        self.assertAlmostEqual(by_name["Ayşe"]["avg_customer_wait_sec"], 20.0)
        self.assertAlmostEqual(by_name["Ayşe"]["max_customer_wait_sec"], 28.0)
        self.assertEqual(by_name["Ali"]["sales_count"], 1)

        # Ceza / puan alanı asla bulunmamalı
        raw_lower = json.dumps(report, ensure_ascii=False).lower()
        for forbidden in ('"penalty"', '"ceza"', '"score"', '"grade"'):
            self.assertNotIn(forbidden, raw_lower)


if __name__ == "__main__":
    unittest.main()
