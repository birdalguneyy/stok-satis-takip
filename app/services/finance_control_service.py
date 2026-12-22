"""Gallus Mama — Finans Kontrol Merkezi hesaplama motoru.

Ciro, tahsilat, kasa ve kâr ayrı tutulur. Aynı para hareketi birden fazla karta
eklenmez. Öğle/gün sonu dondurulmuş snapshot'lar sonradan sessizce değişmez.
"""

from __future__ import annotations

import json
import re
import uuid
from collections import defaultdict
from contextlib import nullcontext
from decimal import Decimal
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.config import TURKEY_TZ, get_turkey_now, get_turkey_now_str
from app.services.credit_service import from_kurus
from app.services.egg_utils import (
    EGGS_PER_KOLI,
    format_koli_parts,
    infer_egg_pack_count,
    kurus_to_tl,
    money_kurus,
)

IBAN_METHODS = {"iban", "havale", "eft"}
POS_METHODS = {"kart", "pos", "kredi_karti", "credit_card"}
CASH_METHODS = {"nakit", "cash"}


def _norm_ts(value: Any) -> str:
    return str(value or "").replace("T", " ").strip()[:19]


def _date_part(value: Any) -> str:
    return _norm_ts(value)[:10]


def _parse_dt(value: Any) -> Optional[datetime]:
    raw = _norm_ts(value)
    if len(raw) < 10:
        return None
    try:
        return datetime.fromisoformat(raw).replace(tzinfo=TURKEY_TZ)
    except ValueError:
        return None


def resolve_date_preset(preset: str, start: Optional[str] = None, end: Optional[str] = None) -> Tuple[Optional[str], Optional[str], str]:
    now = get_turkey_now()
    today = now.date()
    label = preset or "custom"
    p = (preset or "").strip().lower()

    def ymd(d) -> str:
        return d.strftime("%Y-%m-%d")

    if p in ("custom", "özel", "ozel") and start:
        return start[:10], (end or start)[:10], "Özel aralık"
    if p in ("today", "bugun", "bugün"):
        return ymd(today), ymd(today), "Bugün"
    if p in ("yesterday", "dun", "dün"):
        d = today - timedelta(days=1)
        return ymd(d), ymd(d), "Dün"
    if p in ("this_week", "bu_hafta"):
        monday = today - timedelta(days=today.weekday())
        return ymd(monday), ymd(today), "Bu hafta"
    if p in ("last_week", "gecen_hafta", "geçen_hafta"):
        monday = today - timedelta(days=today.weekday() + 7)
        sunday = monday + timedelta(days=6)
        return ymd(monday), ymd(sunday), "Geçen hafta"
    if p in ("this_month", "bu_ay"):
        return ymd(today.replace(day=1)), ymd(today), "Bu ay"
    if p in ("last_month", "gecen_ay", "geçen_ay"):
        first_this = today.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        first_prev = last_prev.replace(day=1)
        return ymd(first_prev), ymd(last_prev), "Geçen ay"
    if p in ("last_7_days", "son_7"):
        return ymd(today - timedelta(days=6)), ymd(today), "Son 7 gün"
    if p in ("last_30_days", "son_30"):
        return ymd(today - timedelta(days=29)), ymd(today), "Son 30 gün"
    if p in ("last_90_days", "son_90"):
        return ymd(today - timedelta(days=89)), ymd(today), "Son 90 gün"
    if p in ("this_year", "bu_yil", "bu_yıl"):
        return ymd(today.replace(month=1, day=1)), ymd(today), "Bu yıl"
    if p in ("last_year", "gecen_yil", "geçen_yıl"):
        y = today.year - 1
        return f"{y}-01-01", f"{y}-12-31", "Geçen yıl"
    if p in ("all", "tumu", "tümü", "all_time"):
        return None, None, "Tüm zamanlar"
    if start or end:
        return (start[:10] if start else None), (end[:10] if end else None), "Özel aralık"
    return ymd(today), ymd(today), "Bugün"


def previous_period(start: Optional[str], end: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if not start or not end:
        return None, None
    s = datetime.strptime(start[:10], "%Y-%m-%d").date()
    e = datetime.strptime(end[:10], "%Y-%m-%d").date()
    days = (e - s).days + 1
    prev_end = s - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days - 1)
    return prev_start.strftime("%Y-%m-%d"), prev_end.strftime("%Y-%m-%d")


def same_weekday_last_week(start: Optional[str], end: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if not start or not end:
        return None, None
    return tuple(
        (_parse_dt(day).date() - timedelta(days=7)).isoformat() for day in (start, end)
    )


def _range_clause(col: str, start: Optional[str], end: Optional[str]) -> Tuple[str, list]:
    sql, params = "", []
    if start:
        sql += f" AND {col} >= ?"
        params.append(start)
    if end:
        sql += f" AND {col} < ?"
        params.append((_parse_dt(end) + timedelta(days=1)).date().isoformat())
    return sql, params


def _expense_ts(expense: Dict[str, Any]) -> str:
    day = str(expense.get("expense_date") or "")[:10]
    created = _norm_ts(expense.get("created_at"))
    return created if created[:10] == day else day


def _slice_bundle(bundle, start, end):
    stamp = {
        "sales": lambda row: _norm_ts(row.get("sold_at")),
        "expenses": _expense_ts,
        "movements": lambda row: _norm_ts(row.get("movement_date")),
        "credits": lambda row: _norm_ts(row.get("tx_date")),
        "refunds": lambda row: _norm_ts(row.get("refunded_at")),
        "audits": lambda row: _norm_ts(row.get("created_at")),
    }
    return {
        **bundle,
        **{
            key: [row for row in bundle[key] if start <= (get_ts(row) if len(get_ts(row)) > 10
                   else get_ts(row) + " 00:00:00") <= end]
            for key, get_ts in stamp.items()
        },
    }


def split_sale_payments(sale: Dict[str, Any]) -> Dict[str, int]:
    """Satış tutarını nakit / POS / IBAN / veresiye kuruşlarına ayırır. Toplam = ciro."""
    total_k = money_kurus(sale.get("total_amount"))
    pm = str(sale.get("payment_method") or "nakit").strip().lower()
    if pm == "pos":
        pm = "kart"
    ch = str(sale.get("channel") or "magaza").strip().lower()
    p_cash = money_kurus(sale.get("paid_cash_amount"))
    p_pos = money_kurus(sale.get("paid_pos_amount"))
    p_iban = money_kurus(sale.get("paid_iban_amount"))
    credit_stored = money_kurus(sale.get("credit_amount"))
    ov = str(sale.get("overpayment_mode") or "").strip().lower()
    over = ov in ("change", "credit")

    cash_k = pos_k = iban_k = credit_k = 0
    if ch == "internet" and pm not in ("veresiye", "karma"):
        if pm in IBAN_METHODS:
            iban_k = total_k
        else:
            pos_k = total_k
    elif pm == "veresiye":
        credit_k = total_k
    elif pm in CASH_METHODS:
        cash_k = p_cash if (over and p_cash > total_k) else total_k
    elif pm in POS_METHODS:
        pos_k = total_k
    elif pm in IBAN_METHODS:
        iban_k = p_iban if p_iban > 0 else total_k
    elif pm == "karma":
        cash_k = max(0, p_cash)
        pos_k = max(0, p_pos)
        iban_k = max(0, p_iban)
        paid = cash_k + pos_k + iban_k
        if not over and paid > total_k and paid > 0:
            # Oranla (kuruş kaybını nakitten düzelt)
            cash_k = int(round(cash_k * total_k / paid))
            pos_k = int(round(pos_k * total_k / paid))
            iban_k = total_k - cash_k - pos_k
            paid = cash_k + pos_k + iban_k
        rem = total_k - paid
        if rem > 0:
            credit_k = rem
        elif rem < 0 and ov != "change":
            credit_k = 0
    else:
        pos_k = total_k

    if pm in CASH_METHODS and credit_stored and not over:
        cash_k = p_cash
        credit_k = credit_stored
    if pm in POS_METHODS and credit_stored:
        pos_k = p_pos
        credit_k = credit_stored
    if pm in IBAN_METHODS and credit_stored:
        credit_k = credit_stored
    return {
        "revenue_k": total_k,
        "cash_k": cash_k,
        "pos_k": pos_k,
        "iban_k": iban_k,
        "credit_k": credit_k,
        "cash_effect_k": cash_k,  # fiziksel kasa girişi (satış anı)
    }


class FinanceControlService:
    def __init__(self, cloud_db) -> None:
        self.cloud = cloud_db

    def _uid(self, user_id) -> int:
        return self.cloud._resolve_user_id(user_id)

    def _hydrate(self, start: Optional[str], end: Optional[str], uid: int) -> None:
        self.cloud.ensure_sales_range_hydrated(
            start_date=start, end_date=end, user_id=uid, include_archive=start is None,
        )
        history_start = start or "0001-01-01"
        self.cloud.ensure_expenses_range_hydrated(start_date=history_start, end_date=end, user_id=uid)
        self.cloud.ensure_cash_movements_range_hydrated(start_date=history_start, end_date=end)

    def _fetch_filtered(
        self,
        uid: int,
        start: Optional[str],
        end: Optional[str],
        filters: Optional[Dict[str, Any]] = None,
        *, conn=None,
    ) -> Dict[str, Any]:
        f = filters or {}
        staff = str(f.get("staff") or "").strip()
        product_q = str(f.get("product") or "").strip().lower()
        brand = str(f.get("brand") or "").strip().lower()
        category = str(f.get("category") or "").strip().lower()
        customer = str(f.get("customer") or "").strip().lower()
        pay = str(f.get("payment_method") or "").strip().lower()
        channel = str(f.get("channel") or "").strip().lower()
        tx_type = str(f.get("tx_type") or "").strip().lower()
        receipt = str(f.get("receipt_no") or "").strip()
        note_q = str(f.get("note") or "").strip().lower()
        min_amt = f.get("min_amount")
        max_amt = f.get("max_amount")
        include_cancelled = str(f.get("include_cancelled") or "").lower() in ("1", "true", "yes")
        only_cancelled = str(f.get("only_cancelled") or "").lower() in ("1", "true", "yes")
        only_edited = str(f.get("only_edited") or "").lower() in ("1", "true", "yes")
        shift_part = str(f.get("shift_part") or "").strip().lower()  # morning|afternoon
        start_time = str(f.get("start_time") or "").strip() or None
        end_time = str(f.get("end_time") or "").strip() or None

        sql_s, sp = _range_clause("sold_at", start, end)
        with (nullcontext(conn) if conn is not None else self.cloud.db.get_connection()) as conn:
            sales = [dict(r) for r in conn.execute(
                f"""
                SELECT * FROM sales
                WHERE (user_id = ? OR user_id IS NULL) {sql_s}
                ORDER BY replace(sold_at, 'T', ' ') DESC, id DESC
                """,
                [uid, *sp],
            ).fetchall()]
            items_by: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
            products: Dict[int, Dict[str, Any]] = {}
            if sales:
                item_range, item_params = _range_clause("s.sold_at", start, end)
                for ir in conn.execute(
                    f"""
                    SELECT si.*, p.brand, p.is_egg_product, p.egg_pack_count, p.stock_quantity,
                           c.name AS category_name
                    FROM sales s
                    JOIN sale_items si ON si.sale_id = s.id
                    LEFT JOIN products p ON p.id = si.product_id AND (p.user_id = ? OR p.user_id IS NULL)
                    LEFT JOIN categories c ON c.id = p.category_id
                    WHERE (s.user_id = ? OR s.user_id IS NULL) {item_range}
                    """,
                    [uid, uid, *item_params],
                ):
                    items_by[int(ir["sale_id"])].append(dict(ir))
            for pr in conn.execute(
                """
                SELECT p.*, c.name AS category_name
                FROM products p
                LEFT JOIN categories c ON c.id = p.category_id
                WHERE (p.user_id = ? OR p.user_id IS NULL)
                """,
                (uid,),
            ).fetchall():
                products[int(pr["id"])] = dict(pr)

            # expense_date is date-only
            exp_sql = "SELECT * FROM expenses WHERE (user_id = ? OR user_id IS NULL)"
            eparams: list = [uid]
            if start:
                exp_sql += " AND expense_date >= ?"
                eparams.append(start)
            if end:
                exp_sql += " AND expense_date <= ?"
                eparams.append(end)
            expenses = [dict(r) for r in conn.execute(exp_sql, eparams).fetchall()]

            sql_m, mp = _range_clause("movement_date", start, end)
            movements = [dict(r) for r in conn.execute(
                f"SELECT * FROM cash_movements WHERE (user_id = ? OR user_id IS NULL) {sql_m} ORDER BY replace(movement_date,'T',' ') ASC, id ASC",
                [uid, *mp],
            ).fetchall()]

            sql_c, cp = _range_clause("tx_date", start, end)
            credits = [dict(r) for r in conn.execute(
                f"""
                SELECT ct.*, cc.name AS customer_name
                FROM credit_transactions ct
                LEFT JOIN credit_customers cc ON cc.id = ct.customer_id
                WHERE (ct.user_id = ? OR ct.user_id IS NULL) {sql_c}
                ORDER BY replace(ct.tx_date,'T',' ') ASC, ct.id ASC
                """,
                [uid, *cp],
            ).fetchall()]

            sql_a, ap = _range_clause("created_at", start, end)
            audits = [dict(r) for r in conn.execute(
                f"SELECT * FROM audit_logs WHERE (user_id = ? OR user_id IS NULL) {sql_a} ORDER BY id DESC",
                [uid, *ap],
            ).fetchall()]

            refunds = []
            try:
                sql_r, rp = _range_clause("refunded_at", start, end)
                refunds = [dict(r) for r in conn.execute(
                    f"SELECT * FROM sale_refunds WHERE (user_id = ? OR user_id IS NULL) AND COALESCE(status,'active') != 'cancelled' {sql_r}",
                    [uid, *rp],
                ).fetchall()]
            except Exception:
                refunds = []

            shift_reports = []
            try:
                sr_sql = "SELECT * FROM shift_reports WHERE (user_id = ? OR user_id IS NULL)"
                sr_p: list = [uid]
                if start:
                    sr_sql += " AND business_date >= ?"
                    sr_p.append(start)
                if end:
                    sr_sql += " AND business_date <= ?"
                    sr_p.append(end)
                sr_sql += " ORDER BY business_date DESC, created_at DESC, id DESC"
                shift_reports = [dict(r) for r in conn.execute(sr_sql, sr_p).fetchall()]
            except Exception:
                shift_reports = []

            cash_days = []
            cd_sql = "SELECT * FROM cash_days WHERE (user_id = ? OR user_id IS NULL)"
            cd_p: list = [uid]
            if start:
                cd_sql += " AND business_date >= ?"
                cd_p.append(start)
            if end:
                cd_sql += " AND business_date <= ?"
                cd_p.append(end)
            cd_sql += " ORDER BY business_date DESC"
            cash_days = [dict(r) for r in conn.execute(cd_sql, cd_p).fetchall()]

        midday_cutoffs: Dict[str, str] = {}
        for d in cash_days:
            b = str(d.get("business_date") or "")[:10]
            ts = _norm_ts(d.get("midday_closed_at"))
            if ts and str(d.get("midday_status") or "").lower() == "completed":
                midday_cutoffs[b] = ts
            else:
                midday_cutoffs.setdefault(b, f"{b} 13:00:00")

        def in_shift(ts: str) -> bool:
            if shift_part not in ("morning", "afternoon", "ogle", "aksam", "öğle"):
                return True
            b = ts[:10]
            cut = midday_cutoffs.get(b) or f"{b} 13:00:00"
            morning = ts <= cut
            if shift_part in ("morning", "ogle", "öğle"):
                return morning
            return not morning

        weekday = f.get("weekday")

        def timestamp_matches(ts: str) -> bool:
            if weekday not in (None, ""):
                dt = _parse_dt(ts)
                if not dt or str(dt.weekday()) != str(weekday):
                    return False
            if start_time or end_time:
                if len(ts) < 16:
                    return False
                clock = ts[11:19] if len(ts) >= 19 else ts[11:16] + ":00"
                if start_time and clock < start_time:
                    return False
                if end_time and clock > (end_time[:6] + "59" if end_time.endswith(":00") else end_time):
                    return False
            return in_shift(ts)

        def matches(row, ts, actor, method="", name="", text=""):
            return (
                timestamp_matches(ts)
                and (not staff or staff.casefold() in str(actor or "").casefold())
                and (not customer or customer in str(name or "").lower())
                and (not pay or pay == method or ({pay, method} <= IBAN_METHODS) or ({pay, method} <= POS_METHODS))
                and (not note_q or note_q in str(text or "").lower())
                and (not receipt or receipt in str(row.get("receipt_no") or row.get("id")))
            )

        filtered_sales = []
        for s in sales:
            st = str(s.get("status") or "active").lower()
            if only_cancelled and st != "cancelled":
                continue
            if not include_cancelled and not only_cancelled and st == "cancelled":
                continue
            if only_edited and int(s.get("edit_count") or 0) <= 0 and not s.get("edited_at"):
                continue
            if staff and staff.casefold() not in str(s.get("created_by") or "").casefold():
                continue
            if customer and customer not in str(s.get("customer_name") or "").lower() and customer not in str(s.get("note") or "").lower():
                continue
            if channel and str(s.get("channel") or "magaza").lower() != channel:
                continue
            if receipt and receipt not in str(s.get("receipt_no") or "") and receipt not in str(s.get("id") or ""):
                continue
            if note_q and note_q not in str(s.get("note") or "").lower() and note_q not in str(s.get("customer_name") or "").lower():
                continue
            amt = float(s.get("total_amount") or 0)
            if min_amt not in (None, "") and amt < float(min_amt):
                continue
            if max_amt not in (None, "") and amt > float(max_amt):
                continue
            ts = _norm_ts(s.get("sold_at"))
            if not timestamp_matches(ts):
                continue
            items = items_by.get(int(s["id"]), [])
            if items:
                total_lines = sum(money_kurus(it["subtotal"]) for it in items)
                final_total = money_kurus(s["total_amount"])
                if total_lines and total_lines != final_total:
                    accumulated = 0
                    last_allocated = 0
                    for it in items:
                        accumulated += money_kurus(it["subtotal"])
                        allocated = round(Decimal(accumulated) * final_total / total_lines)
                        it["subtotal"] = kurus_to_tl(allocated - last_allocated)
                        last_allocated = allocated
            if product_q or brand or category:
                matching_items = []
                for it in items:
                    if product_q and product_q not in str(it.get("product_name") or "").lower():
                        continue
                    if brand and brand not in str(it.get("brand") or "").lower():
                        continue
                    if category and category not in str(it.get("category_name") or "").lower():
                        continue
                    matching_items.append(it)
                if not matching_items:
                    continue
                s["matched_items"] = matching_items
            split = split_sale_payments(s)
            if pay:
                if pay in CASH_METHODS and split["cash_k"] <= 0:
                    continue
                if pay in POS_METHODS and split["pos_k"] <= 0:
                    continue
                if pay in IBAN_METHODS and split["iban_k"] <= 0:
                    continue
                if pay in ("veresiye", "credit") and split["credit_k"] <= 0:
                    continue
            s["items"] = items
            s["_split"] = split
            filtered_sales.append(s)

        allowed_sale_ids = {s["id"] for s in filtered_sales}
        if product_q or brand or category:
            expenses, movements, credits, shift_reports, audits = [], [], [], [], []
            refunds = [r for r in refunds if r.get("sale_id") in allowed_sale_ids]
        expenses = [r for r in expenses if matches(r, _expense_ts(r), r.get("created_by"),
                                                    r.get("payment_method") or "nakit", text=r.get("note"))]
        movements = [r for r in movements if matches(r, _norm_ts(r["movement_date"]), r.get("created_by"),
                                                       "nakit", r.get("customer_name"), r.get("note"))]
        credits = [r for r in credits if matches(r, _norm_ts(r["tx_date"]), r.get("created_by"),
                                                r.get("payment_method"), r.get("customer_name"), r.get("description"))]
        refunds = [r for r in refunds if matches(r, _norm_ts(r["refunded_at"]), r.get("refunded_by"),
                                                   r.get("refund_method"), text=r.get("reason"))]
        audits = [r for r in audits if matches(r, _norm_ts(r["created_at"]), r.get("actor_name"),
                                                 text=r.get("reason"))]
        shift_reports = [r for r in shift_reports if matches(
            r, _norm_ts(r.get("period_end")), r.get("created_by"), text=r.get("staff_note"),
        )]
        sale_types = {"sale", "sales", "cancel"}
        if tx_type and tx_type not in sale_types:
            filtered_sales = []
        if tx_type in sale_types:
            filtered_sales = [s for s in filtered_sales if (s.get("status") == "cancelled") == (tx_type == "cancel")]
        if tx_type and tx_type != "expense" and tx_type != "cancel":
            expenses = []
        if tx_type in ("patron", "cash", "collection", "cancel"):
            movements = [r for r in movements if (
                tx_type == "cash" or (tx_type == "patron" and r.get("category") == "patron_cekis")
                or (tx_type == "collection" and r.get("movement_type") == "tahsilat")
                or (tx_type == "cancel" and r.get("status") == "cancelled")
            )]
        elif tx_type:
            movements = []
        if tx_type and tx_type not in ("collection", "cancel"):
            credits = []
        if tx_type and tx_type != "refund":
            refunds = []
        if tx_type and tx_type != "report":
            shift_reports = []
        if tx_type and tx_type != "audit":
            audits = []
        return {
            "sales": filtered_sales,
            "expenses": expenses,
            "movements": movements,
            "credits": credits,
            "audits": audits,
            "refunds": refunds,
            "shift_reports": shift_reports,
            "cash_days": cash_days,
            "products": products,
            "midday_cutoffs": midday_cutoffs,
            "tx_type": tx_type,
        }

    def _egg_from_item(self, it: Dict[str, Any]) -> Tuple[bool, Optional[int], str, float]:
        is_egg, pack, src = infer_egg_pack_count(
            name=str(it.get("product_name") or ""),
            category_name=str(it.get("category_name") or ""),
            is_egg_product=it.get("is_egg_product"),
            egg_pack_count=it.get("egg_pack_count"),
            snapshot_pack=it.get("egg_pack_count_snapshot"),
            unit=str(it.get("unit") or "adet"),
        )
        qty = float(it.get("quantity") or 0)
        return is_egg, pack, src, qty

    def compute_metrics(self, bundle: Dict[str, Any]) -> Dict[str, Any]:
        revenue_k = cost_k = unknown_cost = 0
        cash_k = pos_k = iban_k = credit_sale_k = 0
        tx_count = 0
        cancelled_k = 0
        cancelled_n = 0
        edited_n = 0
        egg_pieces = 0.0
        egg_rev_k = egg_cost_k = 0
        egg_unknown = 0
        pack_buckets = defaultdict(float)
        unknown_egg_items = 0

        for s in bundle["sales"]:
            st = str(s.get("status") or "active").lower()
            if st == "cancelled":
                cancelled_n += 1
                cancelled_k += money_kurus(s.get("total_amount"))
                continue
            tx_count += 1
            if int(s.get("edit_count") or 0) > 0 or s.get("edited_at"):
                edited_n += 1
            sp = s.get("_split") or split_sale_payments(s)
            revenue_k += sp["revenue_k"]
            cash_k += sp["cash_k"]
            pos_k += sp["pos_k"]
            iban_k += sp["iban_k"]
            credit_sale_k += sp["credit_k"]
            for it in s.get("items") or []:
                sub_k = money_kurus(it.get("subtotal"))
                uc = it.get("unit_cost")
                qty = float(it.get("quantity") or 0)
                if uc is None or uc == "":
                    unknown_cost += 1
                    item_cost_k = None
                else:
                    item_cost_k = money_kurus(Decimal(str(uc)) * Decimal(str(qty)))
                    cost_k += item_cost_k
                is_egg, pack, src, net_qty = self._egg_from_item(it)
                if is_egg:
                    if pack:
                        egg_pieces += net_qty * pack
                        pack_buckets[pack] += net_qty
                    else:
                        unknown_egg_items += 1
                    egg_rev_k += sub_k
                    if item_cost_k is None:
                        egg_unknown += 1
                    else:
                        egg_cost_k += item_cost_k

        coll_cash_k = coll_pos_k = coll_iban_k = 0
        for ct in bundle["credits"]:
            if str(ct.get("status") or "active").lower() == "cancelled":
                continue
            if str(ct.get("tx_type") or "") != "tahsilat":
                continue
            amt_k = int(ct.get("amount_kurus") or 0)
            pm = str(ct.get("payment_method") or "nakit").lower()
            if pm in POS_METHODS:
                coll_pos_k += amt_k
            elif pm in IBAN_METHODS:
                coll_iban_k += amt_k
            else:
                coll_cash_k += amt_k

        other_in_k = other_out_k = patron_k = 0
        for m in bundle["movements"]:
            if str(m.get("status") or "active").lower() == "cancelled":
                continue
            amt_k = money_kurus(m.get("amount"))
            mt = str(m.get("movement_type") or "")
            cat = str(m.get("category") or "genel")
            if mt == "tahsilat":
                coll_cash_k += amt_k  # kasa hareketi tahsilatı (eski kayıtlar)
            elif mt == "kasa_giris":
                other_in_k += amt_k
            elif mt == "kasa_cikis":
                if cat == "patron_cekis":
                    patron_k += amt_k
                else:
                    other_out_k += amt_k

        cash_exp_k = card_exp_k = 0
        for ex in bundle["expenses"]:
            if str(ex.get("status") or "active").lower() == "cancelled":
                continue
            amt_k = money_kurus(ex.get("amount"))
            if str(ex.get("payment_method") or "nakit").lower() == "nakit":
                cash_exp_k += amt_k
            else:
                card_exp_k += amt_k

        refund_cash_k = refund_total_k = 0
        for rf in bundle["refunds"]:
            amt_k = money_kurus(rf.get("total_refund_amount"))
            refund_total_k += amt_k
            egg_pieces -= int(rf.get("egg_refund_pieces") or 0)
            if str(rf.get("refund_method") or "nakit").lower() == "nakit":
                refund_cash_k += amt_k

        # Kasa: POS/IBAN ve yeni veresiye dahil değil
        opening_k = 0
        counted_k = None
        cash_diff_k = None
        days = bundle.get("cash_days") or []
        if len(days) == 1:
            opening_k = money_kurus(days[0].get("opening_amount"))
            if days[0].get("counted_cash") is not None:
                counted_k = money_kurus(days[0].get("counted_cash"))
            if days[0].get("cash_diff") is not None:
                cash_diff_k = money_kurus(days[0].get("cash_diff"))
        elif days:
            opening_k = money_kurus((days[-1] if days else {}).get("opening_amount"))

        expected_cash_k = (
            opening_k + cash_k + coll_cash_k + other_in_k
            - patron_k - cash_exp_k - refund_cash_k - other_out_k
        )
        if counted_k is not None:
            cash_diff_k = counted_k - expected_cash_k

        revenue_k -= refund_total_k
        gross_k = None if unknown_cost or refund_total_k else revenue_k - cost_k
        net_k = None
        if gross_k is not None:
            net_k = gross_k - cash_exp_k - card_exp_k

        egg_fmt = format_koli_parts(egg_pieces)
        avg_basket = kurus_to_tl(int(round(revenue_k / tx_count))) if tx_count else 0.0
        egg_profit = None if egg_unknown else kurus_to_tl(egg_rev_k - egg_cost_k)
        avg_koli_price = kurus_to_tl(int(round(egg_rev_k / egg_fmt["koli"]))) if egg_fmt["koli"] > 0 else None
        avg_egg_price = kurus_to_tl(int(round(egg_rev_k / egg_fmt["pieces"]))) if egg_fmt["pieces"] > 0 else None

        return {
            "revenue": kurus_to_tl(revenue_k),
            "cogs": None if unknown_cost or refund_total_k else kurus_to_tl(cost_k),
            "cogs_known": kurus_to_tl(cost_k),
            "unknown_cost_count": unknown_cost,
            "gross_profit": None if gross_k is None else kurus_to_tl(gross_k),
            "gross_profit_incomplete": bool(unknown_cost),
            "net_profit": None if net_k is None else kurus_to_tl(net_k),
            "tx_count": tx_count,
            "avg_basket": avg_basket,
            "cash_sales": kurus_to_tl(cash_k),
            "pos_sales": kurus_to_tl(pos_k),
            "iban_sales": kurus_to_tl(iban_k),
            "credit_sales": kurus_to_tl(credit_sale_k),
            "credit_collections": kurus_to_tl(coll_cash_k + coll_pos_k + coll_iban_k),
            "credit_collections_cash": kurus_to_tl(coll_cash_k),
            "credit_collections_pos": kurus_to_tl(coll_pos_k),
            "credit_collections_iban": kurus_to_tl(coll_iban_k),
            "other_cash_in": kurus_to_tl(other_in_k),
            "other_cash_out": kurus_to_tl(other_out_k),
            "patron_withdrawals": kurus_to_tl(patron_k),
            "cash_expenses": kurus_to_tl(cash_exp_k),
            "card_expenses": kurus_to_tl(card_exp_k),
            "total_expenses": kurus_to_tl(cash_exp_k + card_exp_k),
            "cash_refunds": kurus_to_tl(refund_cash_k),
            "total_refunds": kurus_to_tl(refund_total_k),
            "opening_cash": kurus_to_tl(opening_k),
            "expected_cash": kurus_to_tl(expected_cash_k) if len(days) == 1 else None,
            "counted_cash": None if counted_k is None else kurus_to_tl(counted_k),
            "cash_diff": None if cash_diff_k is None else kurus_to_tl(cash_diff_k),
            "cancelled_count": cancelled_n,
            "cancelled_amount": kurus_to_tl(cancelled_k),
            "edited_count": edited_n,
            "egg": {
                **egg_fmt,
                "revenue": kurus_to_tl(egg_rev_k),
                "cost": None if egg_unknown else kurus_to_tl(egg_cost_k),
                "profit": egg_profit,
                "unknown_pack_items": unknown_egg_items,
                "unknown_cost_count": egg_unknown,
                "avg_koli_price": avg_koli_price,
                "avg_egg_price": avg_egg_price,
                "packs": {str(k): v for k, v in sorted(pack_buckets.items(), reverse=True)},
            },
        }

    def _delta(self, cur: Optional[float], prev: Optional[float]) -> Dict[str, Any]:
        if cur is None or prev is None:
            return {"pct": None, "abs": None, "dir": "flat"}
        diff = round(float(cur) - float(prev), 2)
        if abs(float(prev)) < 0.0005:
            pct = None if abs(diff) < 0.0005 else 100.0
        else:
            pct = round(100.0 * diff / abs(float(prev)), 1)
        direction = "up" if diff > 0.005 else ("down" if diff < -0.005 else "flat")
        return {"pct": pct, "abs": diff, "dir": direction}

    def overview(self, user_id, *, preset="today", start=None, end=None, filters=None, hydrate_comparisons=True) -> Dict[str, Any]:
        uid = self._uid(user_id)
        start, end, label = resolve_date_preset(preset, start, end)
        self._hydrate(start, end, uid)
        bundle = self._fetch_filtered(uid, start, end, filters)
        metrics = self.compute_metrics(bundle)
        if len(bundle["cash_days"]) > 1:
            latest = bundle["cash_days"][0]["business_date"]
            day_metrics = self.compute_metrics(self._fetch_filtered(uid, latest, latest))
            for key in ("expected_cash", "counted_cash", "cash_diff"):
                metrics[key] = day_metrics[key]
        p_start, p_end = previous_period(start, end)
        w_start, w_end = same_weekday_last_week(start, end)
        def prior(lo, hi):
            if not lo or not hi:
                return {}
            if hydrate_comparisons:
                self._hydrate(lo, hi, uid)
            previous = self._fetch_filtered(uid, lo, hi, filters)
            if not hydrate_comparisons and not any(previous[key] for key in ("sales", "expenses", "movements", "cash_days")):
                return {}
            return self.compute_metrics(previous)

        prev_m = prior(p_start, p_end)
        week_m = prior(w_start, w_end)
        def previous_month(day):
            current = _parse_dt(day).date()
            last_day = current.replace(day=1) - timedelta(days=1)
            return last_day.replace(day=min(current.day, last_day.day)).isoformat()
        month_m = prior(previous_month(start), previous_month(end)) if start and end else {}

        cards = []
        card_defs = [
            ("revenue", "Toplam ciro", "₺", False),
            ("gross_profit", "Brüt kâr", "₺", True),
            ("net_profit", "Net kâr", "₺", True),
            ("cogs", "Satılan ürün maliyeti", "₺", True),
            ("tx_count", "Satış işlemi", "", False),
            ("avg_basket", "Ortalama sepet", "₺", False),
            ("cash_sales", "Nakit satış", "₺", False),
            ("pos_sales", "POS satış", "₺", False),
            ("iban_sales", "IBAN ödemeleri", "₺", False),
            ("credit_sales", "Yeni veresiye satış", "₺", False),
            ("credit_collections", "Veresiye tahsilat", "₺", False),
            ("expected_cash", "Güncel beklenen kasa", "₺", True),
            ("total_expenses", "Giderler", "₺", True),
            ("patron_withdrawals", "Patron nakit alımı", "₺", True),
            ("cancelled_amount", "İptal tutarı", "₺", True),
            ("total_refunds", "İade tutarı", "₺", True),
            ("cash_diff", "Kasa açık / fazla", "₺", True),
        ]
        for key, title, unit, admin_only in card_defs:
            val = metrics.get(key)
            cards.append({
                "key": key,
                "title": title,
                "value": val,
                "unit": unit,
                "vs_prev": self._delta(val if isinstance(val, (int, float)) else None, prev_m.get(key) if isinstance(prev_m.get(key), (int, float)) else None),
                "vs_week": self._delta(val, week_m.get(key)),
                "vs_month": self._delta(val, month_m.get(key)),
                "admin_only": admin_only,
            })
        egg = metrics["egg"]
        cards.insert(14, {
            "key": "egg_koli",
            "title": "Satılan yumurta",
            "value": egg["koli"],
            "unit": "koli",
            "subtitle": f"{int(egg['pieces'])} adet · {egg['parts_label']}",
            "vs_prev": self._delta(egg["koli"], (prev_m.get("egg") or {}).get("koli")),
            "vs_week": self._delta(egg["koli"], (week_m.get("egg") or {}).get("koli")),
            "vs_month": self._delta(egg["koli"], (month_m.get("egg") or {}).get("koli")),
            "admin_only": False,
        })
        alerts = self.build_alerts(uid, start, end, bundle, metrics)
        if prev_m.get("revenue", 0) > 0 and metrics["revenue"] < prev_m["revenue"] * 0.8:
            alerts.append({"id": "sales-drop", "level": "warning", "title": "Ciro önceki döneme göre en az %20 düşük", "entity": "ledger"})
        return {
            "ok": True,
            "period": {"start": start, "end": end, "label": label, "tz": "Europe/Istanbul"},
            "metrics": metrics,
            "previous": prev_m,
            "week_ago": week_m,
            "cards": cards,
            "alerts": alerts,
            "filter_options": self._filter_options(bundle),
        }

    def _filter_options(self, bundle: Dict[str, Any]) -> Dict[str, List[str]]:
        staff = sorted({str(s.get("created_by") or "").strip() for s in bundle["sales"] if s.get("created_by")})
        brands = sorted({str(it.get("brand") or "").strip() for s in bundle["sales"] for it in (s.get("items") or []) if it.get("brand")})
        cats = sorted({str(it.get("category_name") or "").strip() for s in bundle["sales"] for it in (s.get("items") or []) if it.get("category_name")})
        customers = sorted({str(s.get("customer_name") or "").strip() for s in bundle["sales"] if s.get("customer_name")})
        return {"staff": staff, "brands": brands, "categories": cats, "customers": customers}

    def unified_ledger(
        self, user_id, *, preset="today", start=None, end=None, filters=None, page=1, page_size=80, sort="ts", direction="desc", export_all=False, hydrate=True
    ) -> Dict[str, Any]:
        uid = self._uid(user_id)
        start, end, label = resolve_date_preset(preset, start, end)
        if hydrate:
            self._hydrate(start, end, uid)
        bundle = self._fetch_filtered(uid, start, end, filters)
        tx_filter = str((filters or {}).get("tx_type") or "").strip().lower()
        rows: List[Dict[str, Any]] = []

        for s in bundle["sales"]:
            sp = s.get("_split") or split_sale_payments(s)
            st = str(s.get("status") or "active")
            kind = "sale"
            if st == "cancelled":
                kind = "sale_cancel"
            items = s.get("items") or []
            summary = ", ".join(f"{it.get('product_name')} ×{float(it.get('quantity') or 0):g}" for it in items[:4])
            cash_fx = kurus_to_tl(sp["cash_k"]) if st != "cancelled" else 0.0
            rows.append({
                "id": f"sale-{s['id']}",
                "entity": "sale",
                "entity_id": s["id"],
                "receipt_no": s.get("receipt_no") or f"S-{s['id']}",
                "ts": _norm_ts(s.get("sold_at")),
                "date": _date_part(s.get("sold_at")),
                "time": _norm_ts(s.get("sold_at"))[11:16],
                "type": kind,
                "type_label": "İptal satış" if kind == "sale_cancel" else "Satış",
                "staff": s.get("created_by") or "",
                "customer": s.get("customer_name") or "",
                "product_summary": summary,
                "payment_method": s.get("payment_method") or "nakit",
                "amount": float(s.get("total_amount") or 0),
                "cash_effect": cash_fx,
                "status": st,
                "edited": bool(s.get("edited_at") or int(s.get("edit_count") or 0)),
                "channel": s.get("channel") or "magaza",
                "note": s.get("note") or "",
                "detail": s,
            })

        for ex in bundle["expenses"]:
            st = str(ex.get("status") or "active")
            cash_fx = -float(ex.get("amount") or 0) if st != "cancelled" and str(ex.get("payment_method") or "nakit") == "nakit" else 0.0
            ts = _expense_ts(ex)
            rows.append({
                "id": f"exp-{ex['id']}",
                "entity": "expense",
                "entity_id": ex["id"],
                "receipt_no": f"G-{ex['id']}",
                "ts": ts,
                "date": _date_part(ts or ex.get("expense_date")),
                "time": ts[11:16] if len(ts) >= 16 else "",
                "type": "expense" if st != "cancelled" else "expense_cancel",
                "type_label": "Gider",
                "staff": ex.get("created_by") or "",
                "customer": "",
                "product_summary": ex.get("title") or "",
                "payment_method": ex.get("payment_method") or "nakit",
                "amount": float(ex.get("amount") or 0),
                "cash_effect": cash_fx,
                "status": st,
                "edited": False,
                "channel": "",
                "note": ex.get("note") or "",
                "detail": ex,
            })

        for m in bundle["movements"]:
            st = str(m.get("status") or "active")
            mt = str(m.get("movement_type") or "")
            cat = str(m.get("category") or "")
            amt = float(m.get("amount") or 0)
            if mt == "kasa_cikis":
                cash_fx = -amt if st != "cancelled" else 0
                kind = "patron" if cat == "patron_cekis" else "cash_out"
                label_t = "Patron nakit" if kind == "patron" else "Kasa çıkış"
            elif mt == "tahsilat":
                cash_fx = amt if st != "cancelled" else 0
                kind = "collection"
                label_t = "Tahsilat"
            else:
                cash_fx = amt if st != "cancelled" else 0
                kind = "cash_in"
                label_t = "Kasa giriş"
            ts = _norm_ts(m.get("movement_date") or m.get("created_at"))
            rows.append({
                "id": f"mov-{m['id']}",
                "entity": "cash_movement",
                "entity_id": m["id"],
                "receipt_no": f"K-{m['id']}",
                "ts": ts,
                "date": _date_part(ts),
                "time": ts[11:16] if len(ts) >= 16 else "",
                "type": "cash_cancel" if st == "cancelled" else kind,
                "type_label": label_t,
                "staff": m.get("created_by") or "",
                "customer": m.get("customer_name") or "",
                "product_summary": m.get("description") or "",
                "payment_method": "nakit",
                "amount": amt,
                "cash_effect": cash_fx,
                "status": st,
                "edited": False,
                "channel": "",
                "note": m.get("note") or "",
                "detail": m,
            })

        for ct in bundle["credits"]:
            if str(ct.get("tx_type") or "") != "tahsilat":
                continue
            cancelled = str(ct.get("status") or "active") == "cancelled"
            amt = from_kurus(int(ct.get("amount_kurus") or 0))
            pm = str(ct.get("payment_method") or "nakit").lower()
            cash_fx = amt if pm in CASH_METHODS and not cancelled else 0.0
            ts = _norm_ts(ct.get("tx_date"))
            rows.append({
                "id": f"col-{ct['id']}",
                "entity": "credit_tx",
                "entity_id": ct["id"],
                "receipt_no": f"T-{ct['id']}",
                "ts": ts,
                "date": _date_part(ts),
                "time": ts[11:16] if len(ts) >= 16 else "",
                "type": "collection_cancel" if cancelled else "credit_collection",
                "type_label": "Veresiye tahsilat",
                "staff": ct.get("created_by") or "",
                "customer": ct.get("customer_name") or "",
                "product_summary": ct.get("description") or "",
                "payment_method": pm,
                "amount": amt,
                "cash_effect": cash_fx,
                "status": "cancelled" if cancelled else "active",
                "edited": False,
                "channel": "",
                "note": "",
                "detail": ct,
            })

        for sr in bundle["shift_reports"]:
            ts = _norm_ts(sr.get("created_at") or sr.get("period_end"))
            rtype = sr.get("report_type")
            rows.append({
                "id": f"sr-{sr['id']}",
                "entity": "shift_report",
                "entity_id": sr["id"],
                "receipt_no": sr.get("report_no") or f"R-{sr['id']}",
                "ts": ts,
                "date": str(sr.get("business_date") or "")[:10],
                "time": ts[11:16] if len(ts) >= 16 else "",
                "type": "midday_report" if rtype == "midday" else "day_close_report",
                "type_label": "Öğle raporu" if rtype == "midday" else "Gün sonu raporu",
                "staff": sr.get("created_by") or "",
                "customer": "",
                "product_summary": "",
                "payment_method": "",
                "amount": float(sr.get("total_revenue") or 0),
                "cash_effect": 0,
                "status": "frozen" if not sr.get("is_legacy_backfill") else "legacy",
                "edited": False,
                "channel": "",
                "note": sr.get("staff_note") or "",
                "detail": {k: v for k, v in sr.items() if k != "snapshot_json"},
            })

        for rf in bundle["refunds"]:
            ts = _norm_ts(rf.get("refunded_at"))
            amt = float(rf.get("total_refund_amount") or 0)
            cash_fx = -amt if str(rf.get("refund_method") or "nakit") == "nakit" else 0
            rows.append({
                "id": f"rf-{rf['id']}",
                "entity": "refund",
                "entity_id": rf["id"],
                "receipt_no": rf.get("refund_no") or f"I-{rf['id']}",
                "ts": ts,
                "date": _date_part(ts),
                "time": ts[11:16] if len(ts) >= 16 else "",
                "type": "refund",
                "type_label": "İade",
                "staff": rf.get("refunded_by") or "",
                "customer": "",
                "product_summary": "",
                "payment_method": rf.get("refund_method") or "nakit",
                "amount": amt,
                "cash_effect": cash_fx,
                "status": rf.get("status") or "active",
                "edited": False,
                "channel": "",
                "note": rf.get("reason") or "",
                "detail": rf,
            })

        for audit in bundle["audits"]:
            ts = _norm_ts(audit["created_at"])
            rows.append({
                "id": f"audit-{audit['id']}", "entity": "audit", "entity_id": audit["id"],
                "receipt_no": f"D-{audit['id']}", "ts": ts, "date": ts[:10], "time": ts[11:16],
                "type": "audit", "type_label": "Denetim", "staff": audit["actor_name"], "customer": "",
                "product_summary": audit["action"], "payment_method": "", "amount": None, "cash_effect": 0,
                "status": "", "note": audit.get("reason") or "",
            })

        if tx_filter:
            aliases = {
                "sale": {"sale"},
                "sales": {"sale"},
                "cancel": {"sale_cancel", "expense_cancel", "collection_cancel", "cash_cancel"},
                "expense": {"expense"},
                "patron": {"patron"},
                "collection": {"collection", "credit_collection"},
                "refund": {"refund"},
                "report": {"midday_report", "day_close_report"},
                "cash": {"cash_in", "cash_out", "patron", "collection"},
            }
            allowed = aliases.get(tx_filter, {tx_filter})
            rows = [r for r in rows if r["type"] in allowed]

        text_fields = {"ts", "receipt_no", "type_label", "staff", "customer", "product_summary", "payment_method", "status"}
        if sort in {"amount", "cash_effect"}:
            rows.sort(key=lambda r: r.get(sort) or 0, reverse=direction != "asc")
        else:
            key = sort if sort in text_fields else "ts"
            rows.sort(key=lambda r: (str(r.get(key) or "").lower(), r["id"]), reverse=direction != "asc")
        total = len(rows)
        page = max(1, int(page or 1))
        page_size = max(10, min(200, int(page_size or 80)))
        start_i = (page - 1) * page_size
        slice_rows = rows if export_all else rows[start_i:start_i + page_size]
        for r in slice_rows:
            r.pop("detail", None)  # liste hafif; detay ayrı endpoint
        return {
            "ok": True,
            "period": {"start": start, "end": end, "label": label},
            "total": total,
            "page": page,
            "page_size": page_size,
            "rows": slice_rows,
            "metrics": self.compute_metrics(bundle),
        }

    def ledger_detail(self, user_id, entity: str, entity_id: int) -> Dict[str, Any]:
        uid = self._uid(user_id)
        with self.cloud.db.get_connection() as conn:
            if entity == "sale":
                s = conn.execute("SELECT * FROM sales WHERE id = ? AND (user_id = ? OR user_id IS NULL)", (entity_id, uid)).fetchone()
                if not s:
                    return {"ok": False, "message": "Satış bulunamadı"}
                sale = dict(s)
                items = [dict(r) for r in conn.execute("SELECT * FROM sale_items WHERE sale_id = ?", (entity_id,)).fetchall()]
                logs = [dict(r) for r in conn.execute(
                    "SELECT * FROM audit_logs WHERE entity_type IN ('sale','sales') AND entity_id = ? AND user_id = ? ORDER BY id DESC LIMIT 50",
                    (str(entity_id), uid),
                ).fetchall()]
                cost_k = 0
                unknown = 0
                for it in items:
                    if it.get("unit_cost") in (None, ""):
                        unknown += 1
                    else:
                        cost_k += money_kurus(float(it["unit_cost"]) * float(it.get("quantity") or 0))
                split = split_sale_payments(sale)
                profit = None if unknown else kurus_to_tl(split["revenue_k"] - cost_k)
                return {
                    "ok": True,
                    "entity": "sale",
                    "sale": sale,
                    "items": items,
                    "split": {k: kurus_to_tl(v) for k, v in split.items()},
                    "cost": None if unknown else kurus_to_tl(cost_k),
                    "profit": profit,
                    "unknown_cost": unknown,
                    "audit": logs,
                }
            if entity == "shift_report":
                return self.shift_report_detail(uid, entity_id)
            tables = {"expense": "expenses", "cash_movement": "cash_movements", "credit_tx": "credit_transactions",
                      "refund": "sale_refunds", "audit": "audit_logs"}
            if entity in tables:
                row = conn.execute(
                    f"SELECT * FROM {tables[entity]} WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                    (entity_id, uid),
                ).fetchone()
                if row:
                    return {"ok": True, "entity": entity, "record": dict(row)}
        return {"ok": False, "message": "Detay bulunamadı"}

    def charts(self, user_id, *, preset="today", start=None, end=None, filters=None) -> Dict[str, Any]:
        uid = self._uid(user_id)
        start, end, label = resolve_date_preset(preset, start, end)
        self._hydrate(start, end, uid)
        bundle = self._fetch_filtered(uid, start, end, filters)
        hourly = {h: {"revenue": 0.0, "count": 0, "egg_pieces": 0.0, "profit": 0.0} for h in range(24)}
        daily = defaultdict(lambda: {"revenue": 0.0, "count": 0, "profit": 0.0, "egg_koli": 0.0, "cash": 0.0})
        heatmap = [[0.0 for _ in range(24)] for _ in range(7)]
        products: Dict[str, Dict[str, Any]] = {}
        cats: Dict[str, float] = defaultdict(float)
        staff: Dict[str, float] = defaultdict(float)
        pay = {"nakit": 0.0, "pos": 0.0, "iban": 0.0, "veresiye": 0.0}

        for s in bundle["sales"]:
            if str(s.get("status") or "active") == "cancelled":
                continue
            ts = _norm_ts(s.get("sold_at"))
            dt = _parse_dt(ts)
            sp = s.get("_split") or split_sale_payments(s)
            rev = kurus_to_tl(sp["revenue_k"])
            hour = int(ts[11:13]) if len(ts) >= 13 and ts[11:13].isdigit() else 0
            hourly[hour]["revenue"] += rev
            hourly[hour]["count"] += 1
            dayk = ts[:10]
            daily[dayk]["revenue"] += rev
            daily[dayk]["count"] += 1
            daily[dayk]["cash"] += kurus_to_tl(sp["cash_k"])
            if dt:
                heatmap[dt.weekday()][hour] += 1
            pay["nakit"] += kurus_to_tl(sp["cash_k"])
            pay["pos"] += kurus_to_tl(sp["pos_k"])
            pay["iban"] += kurus_to_tl(sp["iban_k"])
            pay["veresiye"] += kurus_to_tl(sp["credit_k"])
            staff[str(s.get("created_by") or "—")] += rev
            item_cost_k = 0
            unknown = False
            for it in s.get("items") or []:
                pname = str(it.get("product_name") or "Ürün")
                qty = float(it.get("quantity") or 0)
                sub = float(it.get("subtotal") or 0)
                cat = str(it.get("category_name") or "Genel")
                cats[cat] += sub
                entry = products.setdefault(pname, {"name": pname, "qty": 0.0, "revenue": 0.0, "cost": 0.0, "unknown_cost": 0, "profit": 0.0})
                entry["qty"] += qty
                entry["revenue"] += sub
                if it.get("unit_cost") in (None, ""):
                    entry["unknown_cost"] += 1
                    unknown = True
                else:
                    c = float(it["unit_cost"]) * qty
                    entry["cost"] += c
                    item_cost_k += money_kurus(c)
                is_egg, pack, _, net_qty = self._egg_from_item(it)
                if is_egg and pack:
                    pieces = net_qty * pack
                    hourly[hour]["egg_pieces"] += pieces
                    daily[dayk]["egg_koli"] += pieces / EGGS_PER_KOLI
            if not unknown:
                p = kurus_to_tl(sp["revenue_k"] - item_cost_k)
                hourly[hour]["profit"] += p
                daily[dayk]["profit"] += p

        for expense in bundle["expenses"]:
            if expense.get("status") != "cancelled":
                bucket = daily[expense["expense_date"][:10]]
                bucket["expense"] = kurus_to_tl(money_kurus(bucket.get("expense")) + money_kurus(expense["amount"]))
        for bucket in daily.values():
            bucket.setdefault("expense", 0)

        for refund in bundle["refunds"]:
            ts = _norm_ts(refund.get("refunded_at"))
            if len(ts) < 16:
                continue
            amount = kurus_to_tl(money_kurus(refund.get("total_refund_amount")))
            hour = int(ts[11:13])
            daily[ts[:10]]["revenue"] -= amount
            hourly[hour]["revenue"] -= amount
            pieces = int(refund.get("egg_refund_pieces") or 0)
            hourly[hour]["egg_pieces"] -= pieces
            daily[ts[:10]]["egg_koli"] -= pieces / EGGS_PER_KOLI
        for e in products.values():
            e["revenue"] = round(e["revenue"], 2)
            e["cost"] = round(e["cost"], 2)
            e["qty"] = round(e["qty"], 3)
            e["profit"] = None if e["unknown_cost"] else round(e["revenue"] - e["cost"], 2)
            e["margin"] = None if e["profit"] is None or e["revenue"] <= 0 else round(100.0 * e["profit"] / e["revenue"], 1)

        top_qty = sorted(products.values(), key=lambda x: x["qty"], reverse=True)[:10]
        top_profit = sorted([p for p in products.values() if p["profit"] is not None], key=lambda x: x["profit"], reverse=True)[:10]

        morning_rev = afternoon_rev = 0.0
        cuts = bundle.get("midday_cutoffs") or {}
        for s in bundle["sales"]:
            if str(s.get("status") or "") == "cancelled":
                continue
            ts = _norm_ts(s.get("sold_at"))
            cut = cuts.get(ts[:10]) or f"{ts[:10]} 13:00:00"
            rev = kurus_to_tl((s.get("_split") or split_sale_payments(s))["revenue_k"])
            if ts <= cut:
                morning_rev += rev
            else:
                afternoon_rev += rev

        cash_timeline = self._cash_running(bundle)

        return {
            "ok": True,
            "period": {"start": start, "end": end, "label": label},
            "hourly": [{"hour": h, **hourly[h]} for h in range(24)],
            "daily": [{"date": k, **{kk: round(vv, 4) if isinstance(vv, float) else vv for kk, vv in v.items()}} for k, v in sorted(daily.items())],
            "heatmap": heatmap,
            "payment_mix": pay,
            "staff": [{"name": k, "revenue": round(v, 2)} for k, v in sorted(staff.items(), key=lambda x: -x[1])],
            "categories": [{"name": k, "revenue": round(v, 2)} for k, v in sorted(cats.items(), key=lambda x: -x[1])],
            "top_products": top_qty,
            "top_profit_products": top_profit,
            "midday_vs_evening": {"morning": round(morning_rev, 2), "afternoon": round(afternoon_rev, 2)},
            "cash_timeline": cash_timeline,
        }

    def _cash_running(self, bundle: Dict[str, Any]) -> List[Dict[str, Any]]:
        events = []
        for day in bundle.get("cash_days") or []:
            events.append({
                "ts": str(day["business_date"]),
                "label": "Açılış kasası",
                "key": f"opening-{day['id']}",
                "amount": day["opening_amount"],
                "sign": "+",
                "opening": True,
            })
        for s in bundle["sales"]:
            if str(s.get("status") or "") == "cancelled":
                continue
            sp = s.get("_split") or split_sale_payments(s)
            cash = kurus_to_tl(sp["cash_k"])
            events.append({
                "key": f"sale-{s['id']}", "ts": _norm_ts(s.get("sold_at")), "label": f"Satış #{s.get('receipt_no') or s['id']}",
                "amount": s["total_amount"], "cash_effect": cash, "sign": "+",
            })
        for ct in bundle["credits"]:
            if str(ct.get("tx_type")) != "tahsilat" or str(ct.get("status")) == "cancelled":
                continue
            pm = str(ct.get("payment_method") or "nakit").lower()
            amt = from_kurus(int(ct.get("amount_kurus") or 0))
            events.append({"key": f"credit-{ct['id']}", "ts": _norm_ts(ct.get("tx_date")),
                           "label": f"Veresiye tahsilat · {pm}", "amount": amt,
                           "cash_effect": amt if pm in CASH_METHODS else 0, "sign": "+"})
        for m in bundle["movements"]:
            if str(m.get("status")) == "cancelled":
                continue
            amt = float(m.get("amount") or 0)
            mt = str(m.get("movement_type") or "")
            cat = str(m.get("category") or "")
            ts = _norm_ts(m.get("movement_date"))
            if mt == "kasa_giris":
                events.append({"key": f"movement-{m['id']}", "ts": ts, "label": m.get("description") or "Kasa giriş", "amount": amt, "sign": "+"})
            elif mt == "kasa_cikis":
                lab = "Patron nakit" if cat == "patron_cekis" else (m.get("description") or "Kasa çıkış")
                events.append({"key": f"movement-{m['id']}", "ts": ts, "label": lab, "amount": amt, "sign": "-"})
            elif mt == "tahsilat":
                events.append({"key": f"movement-{m['id']}", "ts": ts, "label": m.get("description") or "Tahsilat", "amount": amt, "sign": "+"})
        for ex in bundle["expenses"]:
            if str(ex.get("status")) == "cancelled":
                continue
            ts = _expense_ts(ex)
            amt = float(ex.get("amount") or 0)
            events.append({"key": f"expense-{ex['id']}", "ts": ts, "label": ex.get("title") or "Gider",
                           "amount": amt, "cash_effect": -amt if ex.get("payment_method") in CASH_METHODS else 0, "sign": "-"})
        for rf in bundle["refunds"]:
            amt = float(rf.get("total_refund_amount") or 0)
            events.append({"key": f"refund-{rf['id']}", "ts": _norm_ts(rf.get("refunded_at")), "label": "İade",
                           "amount": amt, "cash_effect": -amt if rf.get("refund_method") in CASH_METHODS else 0, "sign": "-"})
        events.sort(key=lambda e: e.get("ts") or "")
        run = None
        previous_date = None
        out = []
        for e in events:
            date = e["ts"][:10]
            if date != previous_date:
                run = None
            previous_date = date
            effect = e.get("cash_effect", e["amount"] if e["sign"] == "+" else -e["amount"])
            if e.get("opening"):
                run = money_kurus(e["amount"])
            elif run is not None:
                run += money_kurus(effect)
            out.append({**e, "cash_effect": effect, "balance": kurus_to_tl(run) if run is not None else None})
        return out

    def cash_ledger(self, user_id, *, business_date=None, preset="today", start=None, end=None, filters=None) -> Dict[str, Any]:
        uid = self._uid(user_id)
        if business_date:
            start = end = str(business_date)[:10]
            label = start
        else:
            start, end, label = resolve_date_preset(preset, start, end)
        self._hydrate(start, end, uid)
        full_bundle = self._fetch_filtered(uid, start, end, None)
        bundle = self._fetch_filtered(uid, start, end, filters) if filters else full_bundle
        metrics = self.compute_metrics(full_bundle)
        timeline = self._cash_running(full_bundle)
        if filters:
            visible = {event["key"] for event in self._cash_running(bundle)}
            timeline = [event for event in timeline if event["key"] in visible]
        patrons = [e for e in timeline if "Patron" in str(e.get("label") or "")]
        diff = metrics.get("cash_diff")
        status = "pending"
        if diff is None and metrics.get("counted_cash") is None:
            status = "pending"
        elif diff is not None and abs(float(diff)) < 0.005:
            status = "match"
        elif diff is not None and float(diff) < 0:
            status = "shortage"
        elif diff is not None:
            status = "surplus"
        return {
            "ok": True,
            "period": {"start": start, "end": end, "label": label},
            "metrics": metrics,
            "timeline": timeline,
            "patron_withdrawals": patrons,
            "cash_status": status,
            "cash_days": [
                {k: v for k, v in d.items() if k != "drawer_transfers_json"}
                for d in bundle["cash_days"]
            ],
        }

    def product_analysis(self, user_id, *, preset="today", start=None, end=None, filters=None, sort="revenue") -> Dict[str, Any]:
        uid = self._uid(user_id)
        start, end, label = resolve_date_preset(preset, start, end)
        self._hydrate(start, end, uid)
        bundle = self._fetch_filtered(uid, start, end, filters)
        p_start, p_end = previous_period(start, end)
        prev_bundle = self._fetch_filtered(uid, p_start, p_end, filters) if p_start else {"sales": []}
        days = 1
        if start and end:
            days = max(1, (datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")).days + 1)

        def agg(sales):
            m: Dict[int, Dict[str, Any]] = {}
            for s in sales:
                if str(s.get("status") or "") == "cancelled":
                    continue
                for it in s.get("matched_items", s.get("items") or []):
                    pid = int(it.get("product_id") or 0)
                    key = pid or hash(str(it.get("product_name")))
                    e = m.setdefault(key, {
                        "product_id": pid or None,
                        "name": it.get("product_name"),
                        "qty": 0.0,
                        "revenue": 0.0,
                        "cost": 0.0,
                        "unknown_cost": 0,
                        "returned_qty": 0.0,
                        "brand": it.get("brand") or "",
                        "category": it.get("category_name") or "",
                        "stock": it.get("stock_quantity"),
                        "unit_cost": it.get("unit_cost"),
                    })
                    e["qty"] += float(it.get("quantity") or 0)
                    e["revenue"] += float(it.get("subtotal") or 0)
                    e["returned_qty"] += float(it.get("returned_qty") or 0)
                    if it.get("unit_cost") in (None, ""):
                        e["unknown_cost"] += 1
                    else:
                        e["cost"] += float(it["unit_cost"]) * float(it.get("quantity") or 0)
            return m

        cur = agg(bundle["sales"])
        prev = agg(prev_bundle.get("sales") or [])
        rows = []
        for key, e in cur.items():
            p = prev.get(key) or {}
            profit = None if e["unknown_cost"] else round(e["revenue"] - e["cost"], 2)
            margin = None if profit is None or e["revenue"] <= 0 else round(100 * profit / e["revenue"], 1)
            avg_daily = round(e["qty"] / days, 3)
            stock = e.get("stock")
            days_left = None
            if stock is not None and avg_daily > 0:
                days_left = round(float(stock) / avg_daily, 1)
            rows.append({
                **e,
                "qty": round(e["qty"], 3),
                "revenue": round(e["revenue"], 2),
                "cost": None if e["unknown_cost"] else round(e["cost"], 2),
                "profit": profit,
                "margin": margin,
                "avg_daily": avg_daily,
                "days_of_stock": days_left,
                "prev_revenue": round(float(p.get("revenue") or 0), 2),
                "change": self._delta(e["revenue"], p.get("revenue") or 0),
            })
        key_map = {"revenue": "revenue", "qty": "qty", "profit": "profit", "margin": "margin"}
        sk = key_map.get(sort, "revenue")
        rows.sort(key=lambda r: (r.get(sk) is None, -(r.get(sk) or 0)))
        return {"ok": True, "period": {"start": start, "end": end, "label": label}, "products": rows, "egg": self.compute_metrics(bundle)["egg"]}

    def egg_analysis(self, user_id, *, preset="today", start=None, end=None, filters=None) -> Dict[str, Any]:
        uid = self._uid(user_id)
        start, end, label = resolve_date_preset(preset, start, end)
        self._hydrate(start, end, uid)
        bundle = self._fetch_filtered(uid, start, end, filters)
        metrics = self.compute_metrics(bundle)
        today = get_turkey_now().strftime("%Y-%m-%d")
        week_s, week_e, _ = resolve_date_preset("this_week")
        month_s, month_e, _ = resolve_date_preset("this_month")
        today_m = self.compute_metrics(self._fetch_filtered(uid, today, today, filters))
        week_m = self.compute_metrics(self._fetch_filtered(uid, week_s, week_e, filters))
        month_m = self.compute_metrics(self._fetch_filtered(uid, month_s, month_e, filters))
        charts = self.charts(uid, preset=preset, start=start, end=end, filters=filters)

        morning_p = afternoon_p = 0.0
        cuts = bundle.get("midday_cutoffs") or {}
        for s in bundle["sales"]:
            if str(s.get("status")) == "cancelled":
                continue
            ts = _norm_ts(s.get("sold_at"))
            cut = cuts.get(ts[:10]) or f"{ts[:10]} 13:00:00"
            for it in s.get("items") or []:
                is_egg, pack, _, net_qty = self._egg_from_item(it)
                if is_egg and pack:
                    pieces = net_qty * pack
                    if ts <= cut:
                        morning_p += pieces
                    else:
                        afternoon_p += pieces

        top_days = sorted(charts["daily"], key=lambda d: d.get("egg_koli") or 0, reverse=True)[:10]
        return {
            "ok": True,
            "period": {"start": start, "end": end, "label": label},
            "eggs_per_koli": EGGS_PER_KOLI,
            "period_egg": metrics["egg"],
            "today": today_m["egg"],
            "week": week_m["egg"],
            "month": month_m["egg"],
            "morning_koli": round(morning_p / EGGS_PER_KOLI, 4),
            "afternoon_koli": round(afternoon_p / EGGS_PER_KOLI, 4),
            "hourly": charts["hourly"],
            "daily": charts["daily"],
            "top_days": top_days,
            "vs_prev": self._delta(metrics["egg"]["koli"], self.compute_metrics(self._fetch_filtered(uid, *previous_period(start, end), filters))["egg"]["koli"] if start else None),
        }

    def staff_performance(self, user_id, *, preset="today", start=None, end=None, filters=None) -> Dict[str, Any]:
        uid = self._uid(user_id)
        start, end, label = resolve_date_preset(preset, start, end)
        self._hydrate(start, end, uid)
        bundle = self._fetch_filtered(uid, start, end, {**(filters or {}), "include_cancelled": "1"})
        by: Dict[str, Dict[str, Any]] = {}

        def slot(name: str) -> Dict[str, Any]:
            return by.setdefault(name or "—", {
                "name": name or "—",
                "sales_count": 0,
                "revenue": 0.0,
                "egg_pieces": 0.0,
                "midday_reports": 0,
                "day_close_reports": 0,
                "cash_shortage": 0.0,
                "cash_surplus": 0.0,
                "cancels": 0,
                "edits": 0,
                "collections": 0.0,
                "first_ts": None,
                "last_ts": None,
            })

        for s in bundle["sales"]:
            name = str(s.get("created_by") or "—")
            e = slot(name)
            ts = _norm_ts(s.get("sold_at"))
            if not e["first_ts"] or ts < e["first_ts"]:
                e["first_ts"] = ts
            if not e["last_ts"] or ts > e["last_ts"]:
                e["last_ts"] = ts
            if str(s.get("status")) == "cancelled":
                e["cancels"] += 1
                continue
            e["sales_count"] += 1
            e["revenue"] += float(s.get("total_amount") or 0)
            if s.get("edited_at") or int(s.get("edit_count") or 0):
                e["edits"] += 1
            for it in s.get("items") or []:
                is_egg, pack, _, net_qty = self._egg_from_item(it)
                if is_egg and pack:
                    e["egg_pieces"] += net_qty * pack
        for sr in bundle["shift_reports"]:
            e = slot(str(sr.get("created_by") or "—"))
            if sr.get("report_type") == "midday":
                e["midday_reports"] += 1
            else:
                e["day_close_reports"] += 1
            diff = sr.get("cash_diff")
            if diff is not None:
                if float(diff) < -0.005:
                    e["cash_shortage"] += abs(float(diff))
                elif float(diff) > 0.005:
                    e["cash_surplus"] += float(diff)
        for d in bundle["cash_days"]:
            name = str(d.get("closed_by") or "")
            if not name:
                continue
            e = slot(name)
            diff = d.get("cash_diff")
            if diff is not None and not any(
                sr.get("report_type") == "day_close" and str(sr.get("business_date"))[:10] == str(d.get("business_date"))[:10]
                for sr in bundle["shift_reports"]
            ):
                if float(diff) < -0.005:
                    e["cash_shortage"] += abs(float(diff))
                elif float(diff) > 0.005:
                    e["cash_surplus"] += float(diff)
        for ct in bundle["credits"]:
            if str(ct.get("tx_type")) != "tahsilat" or str(ct.get("status")) == "cancelled":
                continue
            e = slot(str(ct.get("created_by") or "—"))
            e["collections"] += from_kurus(int(ct.get("amount_kurus") or 0))

        staff = []
        for e in by.values():
            e["revenue"] = round(e["revenue"], 2)
            e["avg_basket"] = round(e["revenue"] / e["sales_count"], 2) if e["sales_count"] else 0
            e["egg"] = format_koli_parts(e["egg_pieces"])
            e["cash_shortage"] = round(e["cash_shortage"], 2)
            e["cash_surplus"] = round(e["cash_surplus"], 2)
            e["collections"] = round(e["collections"], 2)
            staff.append(e)
        staff.sort(key=lambda x: -x["revenue"])
        return {"ok": True, "period": {"start": start, "end": end, "label": label}, "staff": staff}

    def shift_archive(self, user_id, *, start=None, end=None, preset="this_month", filters=None) -> Dict[str, Any]:
        uid = self._uid(user_id)
        start, end, label = resolve_date_preset(preset, start, end)
        self._hydrate(start, end, uid)
        bundle = self._fetch_filtered(uid, start, end, None)
        reports = []
        for sr in self._fetch_filtered(uid, start, end, filters)["shift_reports"] if filters else bundle["shift_reports"]:
            staff = (filters or {}).get("staff")
            if staff and staff.casefold() not in str(sr.get("created_by") or "").casefold():
                continue
            reports.append({k: v for k, v in sr.items() if k != "snapshot_json"})
        # cash_days without frozen report
        reported_dates = {(str(r.get("business_date"))[:10], r.get("report_type")) for r in reports}
        missing = []
        for d in bundle["cash_days"]:
            b = str(d.get("business_date"))[:10]
            if str(d.get("midday_status") or "").lower() == "completed" and (b, "midday") not in reported_dates:
                missing.append({"business_date": b, "type": "midday", "source": "cash_days_live",
                                **{key: d.get(f"midday_{key}") for key in (
                                    "closed_at", "closed_by", "expected_cash", "counted_cash", "cash_diff", "closing_note",
                                )}})
            if str(d.get("status") or "") == "closed" and (b, "day_close") not in reported_dates:
                missing.append({"business_date": b, "type": "day_close", "source": "cash_days_live",
                                **{key: d.get(key) for key in (
                                    "closed_at", "closed_by", "expected_cash", "counted_cash", "cash_diff", "closing_note",
                                )}})
        return {
            "ok": True,
            "period": {"start": start, "end": end, "label": label},
            "reports": reports,
            "live_only": missing,
        }

    def shift_report_detail(self, user_id, report_id: int) -> Dict[str, Any]:
        uid = self._uid(user_id)
        with self.cloud.db.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM shift_reports WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                (report_id, uid),
            ).fetchone()
        if not row:
            return {"ok": False, "message": "Rapor bulunamadı"}
        sr = dict(row)
        snap = {}
        try:
            snap = json.loads(sr.get("snapshot_json") or "{}")
        except Exception:
            snap = {}
        live = self._live_period_metrics(
            uid,
            sr.get("business_date"),
            sr.get("period_start"),
            sr.get("period_end"),
            report_type=sr.get("report_type"),
        )
        counted = sr.get("counted_cash")
        live["counted_cash"] = counted
        live["cash_diff"] = (
            kurus_to_tl(money_kurus(counted) - money_kurus(live["expected_cash"]))
            if counted is not None and live["expected_cash"] is not None else None
        )
        frozen = {k: sr.get(k) for k in (
            "cash_sales", "pos_sales", "iban_sales", "credit_sales", "credit_collections_cash",
            "patron_withdrawals", "cash_expenses", "expected_cash", "counted_cash", "cash_diff",
            "total_revenue", "total_cost", "gross_profit", "egg_total_pieces", "egg_total_koli",
            "sales_count", "cancelled_count", "cancelled_amount",
        )}
        frozen.update({key: sr.get(key) for key in live if key in sr})
        diffs = {}
        for k, fv in frozen.items():
            lv = live.get(k)
            if fv is None or lv is None:
                continue
            try:
                d = round(float(lv) - float(fv), 4)
            except (TypeError, ValueError):
                continue
            if abs(d) >= 0.005:
                diffs[k] = {"frozen": fv, "live": lv, "diff": d}
        edited_after = live.get("edited_after_report") or []
        receipts = {
            row["receipt_no"] for row in (snap.get("transactions") or {}).get("sales", [])
            if row.get("receipt_no")
        }
        found = {r["id"] for r in edited_after}
        if receipts:
            with self.cloud.db.get_connection() as conn:
                revised = conn.execute(
                    """SELECT id, receipt_no, edited_at, cancelled_at FROM sales
                       WHERE user_id = ? AND (edited_at > ? OR cancelled_at > ?)""",
                    (uid, sr["created_at"], sr["created_at"]),
                ).fetchall()
            for current in revised:
                if current["receipt_no"] in receipts and current["id"] not in found:
                    changed = max(_norm_ts(current["edited_at"]), _norm_ts(current["cancelled_at"]))
                    edited_after.append({"id": current["id"], "receipt_no": current["receipt_no"], "edited_at": changed})
        return {
            "ok": True,
            "report": {k: v for k, v in sr.items() if k != "snapshot_json"},
            "snapshot": snap,
            "live": live,
            "diffs": diffs,
            "edited_after_report": edited_after,
            "is_frozen": not bool(sr.get("is_legacy_backfill")),
        }

    def _live_period_metrics(self, uid, business_date, period_start, period_end, report_type="midday") -> Dict[str, Any]:
        b = str(business_date)[:10]
        start = _norm_ts(period_start) or f"{b} 00:00:00"
        end = _norm_ts(period_end) or f"{b} 23:59:59"
        self._hydrate(b, b, uid)
        bundle = self._fetch_filtered(uid, b, b, {"include_cancelled": "1"})
        slim = _slice_bundle(bundle, start, end)
        sales = slim["sales"]
        m = self.compute_metrics(slim)
        edited = []
        for s in bundle["sales"]:
            edited_at = _norm_ts(s.get("edited_at") or s.get("cancelled_at"))
            if edited_at and edited_at > end and s in sales:
                edited.append({"id": s["id"], "receipt_no": s.get("receipt_no"), "edited_at": edited_at})
        return {
            **m,
            "cash_sales": m["cash_sales"],
            "pos_sales": m["pos_sales"],
            "iban_sales": m["iban_sales"],
            "credit_sales": m["credit_sales"],
            "credit_collections_cash": m["credit_collections_cash"],
            "patron_withdrawals": m["patron_withdrawals"],
            "cash_expenses": m["cash_expenses"],
            "expected_cash": m["expected_cash"],
            "counted_cash": m["counted_cash"],
            "cash_diff": m["cash_diff"],
            "total_revenue": m["revenue"],
            "total_cost": m["cogs"],
            "gross_profit": m["gross_profit"],
            "egg_total_pieces": m["egg"]["pieces"],
            "egg_total_koli": m["egg"]["koli"],
            "sales_count": m["tx_count"],
            "cancelled_count": m["cancelled_count"],
            "cancelled_amount": m["cancelled_amount"],
            "edited_after_report": edited,
        }

    def day_compare(self, user_id, business_date: str, midday_report_id: Optional[int] = None, *, filters=None) -> Dict[str, Any]:
        uid = self._uid(user_id)
        b = str(business_date)[:10]
        self._hydrate(b, b, uid)
        bundle = self._fetch_filtered(uid, b, b, filters)
        midday_list = [r for r in bundle["shift_reports"] if r.get("report_type") == "midday"]
        close_list = [r for r in bundle["shift_reports"] if r.get("report_type") == "day_close"]
        chosen = None
        if midday_report_id:
            chosen = next((r for r in midday_list if int(r["id"]) == int(midday_report_id)), None)
        if chosen is None and midday_list:
            chosen = midday_list[0]
        day_row = next((d for d in bundle["cash_days"] if str(d.get("business_date"))[:10] == b), None)
        cutoff = _norm_ts((chosen or {}).get("period_end") or (day_row or {}).get("midday_closed_at"))
        has_measured_cutoff = bool(cutoff)
        cutoff = cutoff or f"{b} 13:00:00"
        if len(cutoff) < 16:
            cutoff = f"{b} 13:00:00"

        morning = self.compute_metrics(_slice_bundle(bundle, f"{b} 00:00:00", cutoff))
        afternoon_bundle = _slice_bundle(bundle, _bump_second(cutoff), f"{b} 23:59:59")
        if afternoon_bundle["cash_days"] and morning["expected_cash"] is not None:
            afternoon_bundle["cash_days"] = [
                {**day, "opening_amount": morning["expected_cash"]} for day in afternoon_bundle["cash_days"]
            ]
        afternoon = self.compute_metrics(afternoon_bundle)
        morning["counted_cash"] = (chosen or {}).get("counted_cash", (day_row or {}).get("midday_counted_cash"))
        morning["cash_diff"] = (
            kurus_to_tl(money_kurus(morning["counted_cash"]) - money_kurus(morning["expected_cash"]))
            if morning["counted_cash"] is not None and morning["expected_cash"] is not None else None
        )
        full = self.compute_metrics(bundle)

        keys = [
            "revenue", "cash_sales", "pos_sales", "iban_sales", "credit_sales",
            "credit_collections", "patron_withdrawals", "total_expenses", "tx_count",
            "gross_profit", "expected_cash", "counted_cash", "cash_diff",
        ]
        table = []
        for k in keys:
            table.append({
                "key": k,
                "morning": morning.get(k) if k != "egg_koli" else morning["egg"]["koli"],
                "afternoon": afternoon.get(k),
                "full": full.get(k),
            })
        table.append({
            "key": "egg_koli",
            "morning": morning["egg"]["koli"],
            "afternoon": afternoon["egg"]["koli"],
            "full": full["egg"]["koli"],
        })
        return {
            "ok": True,
            "business_date": b,
            "cutoff": cutoff,
            "has_measured_cutoff": has_measured_cutoff,
            "midday_reports": [{k: v for k, v in r.items() if k != "snapshot_json"} for r in midday_list],
            "day_close_reports": [{k: v for k, v in r.items() if k != "snapshot_json"} for r in close_list],
            "selected_midday_id": chosen.get("id") if chosen else None,
            "midday_missing": not bool(midday_list) and not (day_row and str(day_row.get("midday_status")) == "completed"),
            "day_close_missing": not bool(close_list) and not (day_row and str(day_row.get("status")) == "closed"),
            "live_midday_only": bool(day_row and str(day_row.get("midday_status")) == "completed" and not midday_list),
            "live_close_only": bool(day_row and str(day_row.get("status")) == "closed" and not close_list),
            "morning": morning,
            "afternoon": afternoon,
            "full": full,
            "table": table,
            "day": day_row,
        }

    def build_alerts(self, uid, start, end, bundle, metrics) -> List[Dict[str, Any]]:
        alerts = []
        today = get_turkey_now().strftime("%Y-%m-%d")
        if start == end == today or (start is None):
            day = next((d for d in bundle["cash_days"] if str(d.get("business_date"))[:10] == today), None)
            now_h = get_turkey_now().hour
            if now_h >= 13 and (not day or str(day.get("midday_status") or "") != "completed"):
                alerts.append({"id": "midday-missing", "level": "warning", "title": "Öğle raporu alınmamış", "entity": "shift", "date": today})
            if now_h >= 20 and (not day or str(day.get("status")) != "closed"):
                alerts.append({"id": "close-missing", "level": "warning", "title": "Gün sonu raporu alınmamış", "entity": "shift", "date": today})
        diff = metrics.get("cash_diff")
        if diff is not None:
            if float(diff) < -0.005:
                alerts.append({"id": "cash-short", "level": "danger", "title": f"Kasa açığı {diff:.2f} ₺", "entity": "cash", "value": diff})
            elif float(diff) > 0.005:
                alerts.append({"id": "cash-over", "level": "warning", "title": f"Kasa fazlası {diff:.2f} ₺", "entity": "cash", "value": diff})
        # opening vs previous close
        days = sorted(bundle.get("cash_days") or [], key=lambda d: str(d.get("business_date") or ""))
        for i in range(1, len(days)):
            prev, cur = days[i - 1], days[i]
            prev_c = prev.get("counted_cash")
            cur_o = cur.get("opening_amount")
            if prev_c is not None and cur_o is not None and abs(float(prev_c) - float(cur_o)) >= 0.05:
                alerts.append({
                    "id": f"open-mismatch-{cur.get('business_date')}",
                    "level": "warning",
                    "title": f"{cur.get('business_date')} açılışı önceki kapanışla uyuşmuyor",
                    "entity": "cash",
                    "value": round(float(cur_o) - float(prev_c), 2),
                })
        if metrics.get("cancelled_amount", 0) and metrics["revenue"] and metrics["cancelled_amount"] > metrics["revenue"] * 0.15:
            alerts.append({"id": "high-cancel", "level": "warning", "title": "Olağan dışı yüksek iptal tutarı", "entity": "audit", "value": metrics["cancelled_amount"]})
        if metrics.get("unknown_cost_count"):
            alerts.append({"id": "unknown-cost", "level": "info", "title": f"{metrics['unknown_cost_count']} kalemde maliyet bilgisi yok", "entity": "product"})
        seen_sales = set()
        for sale in bundle["sales"]:
            if sale.get("status") == "cancelled":
                continue
            signature = (sale["sold_at"], sale.get("customer_name"), sale.get("created_by"),
                         money_kurus(sale["total_amount"]), sale["item_count"])
            if signature in seen_sales:
                alerts.append({"id": f"duplicate-{sale['id']}", "title": "Olası mükerrer satış",
                               "level": "warning", "entity": "sale", "entity_id": sale["id"]})
                break
            seen_sales.add(signature)
        # below cost
        below = 0
        for s in bundle["sales"]:
            if str(s.get("status")) == "cancelled":
                continue
            for it in s.get("items") or []:
                if it.get("unit_cost") not in (None, "") and float(it.get("unit_price") or 0) + 0.001 < float(it["unit_cost"]):
                    below += 1
        if below:
            alerts.append({"id": "below-cost", "level": "danger", "title": f"{below} kalem maliyetinin altında satılmış", "entity": "product"})
        # negative stock
        for p in (bundle.get("products") or {}).values():
            if float(p.get("stock_quantity") or 0) < -0.0001:
                alerts.append({"id": f"neg-stock-{p.get('id')}", "level": "warning", "title": f"Negatif stok: {p.get('name')}", "entity": "product", "entity_id": p.get("id")})
                break
        # edited after report
        for sr in bundle["shift_reports"]:
            end_ts = _norm_ts(sr.get("period_end") or sr.get("created_at"))
            for s in bundle["sales"]:
                ed = _norm_ts(s.get("edited_at") or s.get("cancelled_at"))
                if ed and end_ts and ed > end_ts and _date_part(s.get("sold_at")) == str(sr.get("business_date"))[:10]:
                    alerts.append({
                        "id": f"edit-after-{sr.get('id')}-{s.get('id')}",
                        "level": "info",
                        "title": "Rapor sonrasında satış düzenlenmiş",
                        "entity": "sale",
                        "entity_id": s.get("id"),
                    })
                    break
        overdue = 0
        today = get_turkey_now().strftime("%Y-%m-%d")
        try:
            with self.cloud.db.get_connection() as conn:
                rows = conn.execute(
                    """
                    SELECT due_date FROM credit_customers
                    WHERE (user_id = ? OR user_id IS NULL) AND due_date IS NOT NULL AND due_date != '' AND due_date < ?
                    """,
                    (uid, today),
                ).fetchall()
                overdue = len(rows)
        except Exception:
            overdue = 0
        if overdue:
            alerts.append({"id": "overdue-credit", "level": "warning", "title": f"{overdue} vadesi geçmiş veresiye hesabı", "entity": "credit"})
        return alerts[:40]

    def forecast_input(self, user_id, *, preset, start, end, filters):
        uid = self._uid(user_id)
        start, end, _ = resolve_date_preset(preset, start, end)
        self._hydrate(start, end, uid)
        return self._fetch_filtered(uid, start, end, filters)

    def advisor_context(self, user_id, *, start=None, end=None, preset="today", filters=None) -> Dict[str, Any]:
        ov = self.overview(user_id, preset=preset, start=start, end=end, filters=filters)
        charts = self.charts(user_id, preset=preset, start=start, end=end, filters=filters)
        egg = ov["metrics"]["egg"]
        peak = max(charts["hourly"], key=lambda h: h["revenue"]) if charts["hourly"] else {"hour": None, "revenue": 0}
        top = charts["top_profit_products"][:5]
        return {
            "period": ov["period"],
            "metrics": ov["metrics"],
            "alerts": ov["alerts"],
            "peak_hour": peak,
            "midday_vs_evening": charts["midday_vs_evening"],
            "top_profit_products": top,
            "egg": egg,
            "assumptions": [
                "Tahminler geçmiş satışlara dayanır; gerçek satış değildir.",
                "Kâr, satış anındaki birim maliyet (unit_cost) varsa hesaplanır.",
                "Veresiye tahsilatı ciroya eklenmez.",
                "POS ve IBAN fiziksel kasaya dahil edilmez.",
            ],
        }

    def capture_shift_report(
        self,
        *,
        user_id,
        report_type: str,
        business_date: str,
        actor: Optional[Dict[str, Any]] = None,
        cash_day: Optional[Dict[str, Any]] = None,
        counted_cash: Optional[float] = None,
        entered_pos: Optional[float] = None,
        staff_note: str = "",
        conn=None,
        period_start: Optional[str] = None,
        period_end: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        uid = self._uid(user_id)
        b = str(business_date)[:10]
        rtype = "midday" if report_type == "midday" else "day_close"
        now = get_turkey_now_str()
        p_start = period_start or f"{b} 00:00:00"
        p_end = min(period_end or now, f"{b} 23:59:59")
        bundle = self._fetch_filtered(uid, b, b, {"include_cancelled": "1"}, conn=conn)
        slim = _slice_bundle(bundle, p_start, p_end)
        m = self.compute_metrics(slim)
        day = cash_day or next((d for d in bundle["cash_days"] if str(d.get("business_date"))[:10] == b), {}) or {}
        products_sold = []
        for s in slim["sales"]:
            if str(s.get("status")) == "cancelled":
                continue
            for it in s.get("items") or []:
                products_sold.append({
                    "sale_id": s["id"],
                    "product_name": it.get("product_name"),
                    "qty": it.get("quantity"),
                    "subtotal": it.get("subtotal"),
                })
        sale_ids = [s["id"] for s in slim["sales"]]
        snapshot = {
            "sale_ids": sale_ids,
            "products": products_sold,
            "transactions": {key: slim[key] for key in ("sales", "expenses", "movements", "credits", "refunds")},
            "metrics": m,
            "captured_at": now,
        }
        report_no = f"GM-{'OG' if rtype == 'midday' else 'GS'}-{b.replace('-', '')}-{uuid.uuid4().hex[:6].upper()}"
        act = actor or {"name": "Sistem", "role": "patron"}
        counted = counted_cash if counted_cash is not None else (day.get("midday_counted_cash") if rtype == "midday" else day.get("counted_cash"))
        cash_diff = None
        if counted is not None:
            cash_diff = kurus_to_tl(money_kurus(counted) - money_kurus(m["expected_cash"]))
        pos = entered_pos if entered_pos is not None else (
            day.get("midday_entered_pos") if rtype == "midday" else day.get("entered_pos_total")
        )
        expected_pos = kurus_to_tl(money_kurus(m["pos_sales"]) + money_kurus(m["credit_collections_pos"]))
        pos_diff = kurus_to_tl(money_kurus(pos) - money_kurus(expected_pos)) if pos is not None else None
        with (nullcontext(conn) if conn is not None else self.cloud.db.get_connection()) as conn:
            cur = conn.execute(
                """
                INSERT INTO shift_reports (
                    report_no, user_id, cash_day_id, business_date, report_type,
                    period_start, period_end, created_at, created_by, created_by_role,
                    opening_cash, midday_cash, cash_sales, pos_sales, iban_sales, credit_sales,
                    credit_collections_cash, credit_collections_pos, credit_collections_iban,
                    other_cash_in, other_cash_out, patron_withdrawals,
                    cash_expenses, card_expenses, total_expenses, cash_refunds, total_refunds,
                    expected_cash, counted_cash, cash_diff, expected_pos, entered_pos, pos_diff,
                    lower_drawer_cash, upper_drawer_cash, staff_note,
                    total_revenue, total_cost, gross_profit, unknown_cost_count, sales_count,
                    egg_total_pieces, egg_total_koli, cancelled_count, cancelled_amount, edited_count,
                    snapshot_json, is_legacy_backfill, synced_to_cloud
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)
                """,
                (
                    report_no, uid, day.get("id"), b, rtype,
                    p_start, p_end, now, str(act.get("name") or "Sistem"), str(act.get("role") or "patron"),
                    float(day.get("opening_amount") or 0),
                    float(day.get("midday_counted_cash") or 0) if rtype == "day_close" else None,
                    m["cash_sales"], m["pos_sales"], m["iban_sales"], m["credit_sales"],
                    m["credit_collections_cash"], m["credit_collections_pos"], m["credit_collections_iban"],
                    m["other_cash_in"], m["other_cash_out"], m["patron_withdrawals"],
                    m["cash_expenses"], m["card_expenses"], m["total_expenses"], m["cash_refunds"], m["total_refunds"],
                    m["expected_cash"], counted, cash_diff,
                    expected_pos, pos, pos_diff,
                    day.get("midday_lower_drawer_cash") if rtype == "midday" else day.get("lower_drawer_cash"),
                    day.get("midday_upper_drawer_cash") if rtype == "midday" else day.get("upper_drawer_cash"),
                    staff_note or (day.get("midday_closing_note") if rtype == "midday" else day.get("closing_note")) or "",
                    m["revenue"], m["cogs"], m["gross_profit"], m["unknown_cost_count"], m["tx_count"],
                    int(m["egg"]["pieces"]), m["egg"]["koli"], m["cancelled_count"], m["cancelled_amount"], m["edited_count"],
                    json.dumps(snapshot, ensure_ascii=False), 0,
                ),
            )
            rid = cur.lastrowid
        return {"id": rid, "report_no": report_no, "report_type": rtype, "business_date": b}

    def export_payload(self, user_id, report_kind: str, **kwargs) -> Dict[str, Any]:
        kind = (report_kind or "daily").strip().lower()
        if kind in ("daily", "gunluk", "sales"):
            data = self.unified_ledger(user_id, export_all=True, **kwargs)
            headers = ["İşlem No", "Tarih", "Saat", "Tür", "Çalışan", "Müşteri", "Özet", "Ödeme", "Tutar", "Kasa etkisi", "Durum"]
            rows = [[r.get("receipt_no"), r.get("date"), r.get("time"), r.get("type_label"), r.get("staff"), r.get("customer"), r.get("product_summary"), r.get("payment_method"), r.get("amount"), r.get("cash_effect"), r.get("status")] for r in data["rows"]]
            title = "Günlük Satış / İşlem Raporu"
            summary = [("Ciro", data["metrics"]["revenue"]), ("Nakit", data["metrics"]["cash_sales"]), ("POS", data["metrics"]["pos_sales"]), ("Kâr", data["metrics"]["gross_profit"])]
        elif kind in ("egg", "yumurta"):
            data = self.egg_analysis(user_id, **kwargs)
            e = data["period_egg"]
            headers = ["Metrik", "Değer"]
            rows = [
                ["Koli", e["koli"]], ["Adet", e["pieces"]], ["Ciro", e["revenue"]],
                ["Maliyet", e.get("cost")], ["Kâr", e.get("profit")],
            ]
            title = "Yumurta Satış Raporu"
            summary = [("Koli", e["koli"]), ("Adet", e["pieces"])]
        elif kind in ("product", "kar", "kâr"):
            data = self.product_analysis(user_id, **kwargs)
            headers = ["Ürün", "Adet", "Ciro", "Maliyet", "Kâr", "Marj %"]
            rows = [[p["name"], p["qty"], p["revenue"], p.get("cost"), p.get("profit"), p.get("margin")] for p in data["products"]]
            title = "Ürün Kârlılık Raporu"
            summary = []
        elif kind in ("staff", "calisan"):
            data = self.staff_performance(user_id, **kwargs)
            headers = ["Çalışan", "Satış adedi", "Ciro", "Ort. sepet", "Yumurta koli", "İptal", "Düzenleme", "Kasa açık", "Kasa fazla"]
            rows = [[s["name"], s["sales_count"], s["revenue"], s["avg_basket"], s["egg"]["koli"], s["cancels"], s["edits"], s["cash_shortage"], s["cash_surplus"]] for s in data["staff"]]
            title = "Çalışan Performans Raporu"
            summary = []
        elif kind in ("cash", "kasa"):
            data = self.cash_ledger(user_id, **kwargs)
            headers = ["Tarih/saat", "Açıklama", "İşaret", "Tutar", "Bakiye"]
            rows = [[e.get("ts"), e.get("label"), e.get("sign"), e.get("amount"), e.get("balance")] for e in data["timeline"]]
            title = "Kasa Hareketleri"
            summary = [("Beklenen kasa", data["metrics"]["expected_cash"]), ("Fark", data["metrics"]["cash_diff"])]
        elif kind in ("credit", "veresiye"):
            kwargs["filters"] = {**kwargs.get("filters", {}), "tx_type": "collection"}
            data = self.unified_ledger(user_id, export_all=True, **kwargs)
            headers = ["No", "Tarih", "Saat", "Müşteri", "Tutar", "Yöntem"]
            rows = [[r.get("receipt_no"), r.get("date"), r.get("time"), r.get("customer"), r.get("amount"), r.get("payment_method")] for r in data["rows"]]
            title = "Veresiye Tahsilat Raporu"
            summary = [("Tahsilat", data["metrics"]["credit_collections"])]
        elif kind in ("audit", "iptal"):
            uid = self._uid(user_id)
            start, end, _ = resolve_date_preset(kwargs.get("preset") or "today", kwargs.get("start"), kwargs.get("end"))
            bundle = self._fetch_filtered(uid, start, end, {"only_cancelled": "1", "include_cancelled": "1"})
            headers = ["Satış", "Tarih", "Tutar", "İptal eden", "Neden"]
            rows = []
            for s in bundle["sales"]:
                if str(s.get("status")) != "cancelled":
                    continue
                rows.append([s.get("receipt_no") or s["id"], _norm_ts(s.get("sold_at")), s.get("total_amount"), s.get("cancelled_by"), s.get("cancel_reason")])
            title = "İptal ve Düzenleme Geçmişi"
            summary = []
            data = {"period": {"start": start, "end": end, "label": "İptaller"}}
        elif kind in ("compare", "ogle"):
            b = kwargs.get("business_date") or resolve_date_preset("today")[0]
            data = self.day_compare(user_id, b, kwargs.get("midday_report_id"))
            headers = ["Kalem", "Öğle öncesi", "Öğle sonrası", "Tam gün"]
            rows = [[r["key"], r["morning"], r["afternoon"], r["full"]] for r in data["table"]]
            title = "Öğle / Akşam Karşılaştırma"
            summary = []
        elif kind in ("midday", "day_close", "shift"):
            arch = self.shift_archive(user_id, **kwargs)
            headers = ["Rapor No", "Tür", "Tarih", "Çalışan", "Ciro", "Beklenen kasa", "Sayılan", "Fark"]
            rows = [[r.get("report_no"), r.get("report_type"), r.get("business_date"), r.get("created_by"), r.get("total_revenue"), r.get("expected_cash"), r.get("counted_cash"), r.get("cash_diff")] for r in arch["reports"]]
            title = "Öğle ve Gün Sonu Raporları"
            summary = []
            data = arch
        else:
            data = self.overview(user_id, **kwargs)
            headers = ["Kart", "Değer"]
            rows = [[c["title"], c["value"]] for c in data["cards"]]
            title = "Aylık Finans Özeti"
            summary = [("Ciro", data["metrics"]["revenue"])]
        period = (data.get("period") or {})
        return {
            "title": title,
            "headers": headers,
            "rows": rows,
            "summary": summary,
            "period_label": period.get("label") or f"{period.get('start') or ''} — {period.get('end') or ''}",
        }


def _bump_second(ts: str) -> str:
    dt = _parse_dt(ts)
    if not dt:
        return ts
    nxt = dt + timedelta(seconds=1)
    return nxt.strftime("%Y-%m-%d %H:%M:%S")
