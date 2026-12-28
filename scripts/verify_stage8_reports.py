"""Aşama 8 doğrulama betiği: çalışan yüz kaydı ayrımı ve SQLite tabanlı performans raporu."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.vision import CustomerFaceVault, StaffPerformanceReporter  # noqa: E402


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="gallus_s8_bench_") as td:
        tmp = Path(td)
        vault = CustomerFaceVault(tmp, require_explicit_consent=False)
        rng = np.random.default_rng(1)
        s_emb = rng.normal(size=128).astype(np.float32)
        c_emb = -s_emb
        vault.enroll_staff_embedding(staff_id="st_1", display_name="Ayşe", embedding=s_emb, role="kasiyer")
        vault.enroll_embedding(customer_id="cu_1", display_name="Mehmet", embedding=c_emb, profile_type="customer")

        db_path = tmp / "sales.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE sales (id INTEGER, total_amount REAL, sold_at TEXT, status TEXT, channel TEXT, created_by TEXT)")
        conn.executemany(
            "INSERT INTO sales VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, 150.0, "2026-12-29 10:05:00", "active", "magaza", "Ayşe"),
                (2, 300.0, "2026-12-29 10:20:00", "active", "magaza", "Ayşe"),
                (3, 180.0, "2026-12-29 11:00:00", "active", "magaza", "Ali"),
            ],
        )
        conn.commit()
        conn.close()

        reporter = StaffPerformanceReporter()
        reporter.record_customer_wait(cashier_name="Ayşe", wait_sec=12.0, recorded_at="2026-12-29T10:04:00+03:00")
        reporter.record_customer_wait(cashier_name="Ayşe", wait_sec=28.0, recorded_at="2026-12-29T10:19:00+03:00")
        reporter.record_customer_wait(cashier_name="Ali", wait_sec=15.0, recorded_at="2026-12-29T10:59:00+03:00")

        t0 = time.perf_counter()
        report = reporter.build_report_from_sqlite(
            db_path,
            alerts=[{"created_at": "2026-12-29 10:15:00", "resolved_by": "Ayşe", "status": "receipt_verified"}],
            date_filter="2026-12-29",
        )
        report_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        print(
            json.dumps(
                {
                    "staff_faces_registered": len(vault.list_profiles(profile_type="staff")),
                    "customer_faces_registered": len(vault.list_profiles(profile_type="customer")),
                    "report_generation_ms": report_ms,
                    "report": report,
                },
                ensure_ascii=False,
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
