"""Aşama 8: Çalışan performans raporları (satış adedi, fiş kontrol uyarısı, müşteri bekleme süresi).

Politika:
- Yüz tanıma yoklama/mesai takibi için KULLANILMAZ.
- Otomatik ceza, puanlama veya not verme kararı YOKTUR; yalnızca nesnel gözlem sayıları raporlanır.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from app.config import TURKEY_TZ


def _now_iso() -> str:
    return datetime.now(TURKEY_TZ).isoformat(timespec="seconds")


class StaffPerformanceReporter:
    """Çalışan başına nesnel operasyonel özet raporu üretir."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._wait_samples: List[Dict[str, Any]] = []

    def record_customer_wait(
        self,
        *,
        cashier_name: str,
        wait_sec: float,
        track_id: Optional[int] = None,
        recorded_at: Optional[str] = None,
    ) -> None:
        name = str(cashier_name or "Bilinmeyen").strip() or "Bilinmeyen"
        sample = {
            "cashier_name": name,
            "wait_sec": max(0.0, float(wait_sec)),
            "track_id": int(track_id) if track_id is not None else None,
            "recorded_at": str(recorded_at or _now_iso()),
        }
        with self._lock:
            self._wait_samples.append(sample)
            self._wait_samples = self._wait_samples[-2000:]

    def build_report(
        self,
        *,
        sales: Sequence[Dict[str, Any]] = (),
        alerts: Sequence[Dict[str, Any]] = (),
        date_filter: Optional[str] = None,
    ) -> Dict[str, Any]:
        day = str(date_filter or "").strip()[:10]
        buckets: Dict[str, Dict[str, Any]] = {}

        def _ensure(name: str) -> Dict[str, Any]:
            clean = str(name or "Bilinmeyen").strip() or "Bilinmeyen"
            if clean not in buckets:
                buckets[clean] = {
                    "staff_name": clean,
                    "sales_count": 0,
                    "total_sales_amount": 0.0,
                    "receipt_check_alert_count": 0,
                    "alert_status_breakdown": {
                        "pending_review": 0,
                        "receipt_verified": 0,
                        "no_sale_confirmed": 0,
                        "false_alarm": 0,
                    },
                    "wait_sample_count": 0,
                    "avg_customer_wait_sec": 0.0,
                    "max_customer_wait_sec": 0.0,
                    "_waits": [],
                }
            return buckets[clean]

        for sale in sales:
            status = str(sale.get("status") or "active").lower()
            if status == "cancelled":
                continue
            sold_at = str(sale.get("sold_at") or "")
            if day and sold_at and not sold_at.startswith(day):
                continue
            staff = sale.get("created_by") or sale.get("cashier_name") or "Bilinmeyen"
            b = _ensure(staff)
            b["sales_count"] += 1
            b["total_sales_amount"] = round(b["total_sales_amount"] + float(sale.get("total_amount") or 0.0), 2)

        for alert in alerts:
            created_at = str(alert.get("created_at") or "")
            if day and created_at and not created_at.startswith(day):
                continue
            staff = alert.get("cashier_name") or alert.get("resolved_by") or "Bilinmeyen"
            b = _ensure(staff)
            b["receipt_check_alert_count"] += 1
            st = str(alert.get("status") or "pending_review")
            if st in b["alert_status_breakdown"]:
                b["alert_status_breakdown"][st] += 1

        with self._lock:
            waits = list(self._wait_samples)
        for sample in waits:
            rec_at = str(sample.get("recorded_at") or "")
            if day and rec_at and not rec_at.startswith(day):
                continue
            b = _ensure(sample["cashier_name"])
            b["_waits"].append(float(sample["wait_sec"]))

        staff_rows: List[Dict[str, Any]] = []
        for row in buckets.values():
            w_list = row.pop("_waits")
            if w_list:
                row["wait_sample_count"] = len(w_list)
                row["avg_customer_wait_sec"] = round(sum(w_list) / len(w_list), 2)
                row["max_customer_wait_sec"] = round(max(w_list), 2)
            staff_rows.append(row)

        staff_rows.sort(key=lambda r: (-r["sales_count"], r["staff_name"]))
        return {
            "generated_at": _now_iso(),
            "date_filter": day or None,
            "uses_face_for_attendance": False,
            "automated_penalty_or_scoring": False,
            "staff_count": len(staff_rows),
            "staff": staff_rows,
        }

    def build_report_from_sqlite(
        self,
        db_path: Path | str,
        *,
        alerts: Sequence[Dict[str, Any]] = (),
        date_filter: Optional[str] = None,
    ) -> Dict[str, Any]:
        path = Path(db_path)
        sales_rows: List[Dict[str, Any]] = []
        if path.is_file():
            conn = sqlite3.connect(str(path))
            conn.row_factory = sqlite3.Row
            try:
                cur = conn.execute(
                    "SELECT id, total_amount, sold_at, status, channel, created_by "
                    "FROM sales WHERE status = 'active' AND channel = 'magaza'"
                )
                sales_rows = [dict(r) for r in cur.fetchall()]
            finally:
                conn.close()
        return self.build_report(sales=sales_rows, alerts=alerts, date_filter=date_filter)
