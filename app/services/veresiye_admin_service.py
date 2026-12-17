"""Gelişmiş Veresiye (Cari Hesap) Yönetici & Finansal Kayıt Güvenliği Servisi (Bölüm 9).

Temel ilkeler:
- Müşteri bakiyesi asla doğrudan üzerine yazılarak değiştirilmez; her işlem ayrı bir
  değişmez finansal hareket (credit_transactions) olarak tam sayı kuruş cinsinden yazılır.
- Eski kayıtlar fiziksel olarak silinmez; hatalı işlemler ters kayıt veya düzeltme
  hareketiyle iptal/düzeltme edilir, orijinal oluşturma zamanı korunur.
- Borç düzeltmesi / silme / iskonto hareketleri gerçek nakit/POS tahsilatı olarak
  gösterilmez (kasa mutabakatını ve stokları kesinlikle etkilemez!).
- Tüm yönetici düzenlemeleri merkezi audit_logs tablosuna ve Firestore'a işlenir.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from app.config import get_turkey_now, get_turkey_now_str
from app.services.credit_service import from_kurus, to_kurus
from app.services.security_service import log_audit, normalize_role


ADJUSTMENT_SUBTYPES = {
    "set_balance": ("duzeltme", 0, "duzeltme", "Yönetici Bakiye Düzeltmesi"),
    "manual_debt": ("borc", 1, "duzeltme", "Manuel Borç Ekleme"),
    "adjustment_plus": ("borc", 1, "duzeltme", "Borç Artırma Düzeltmesi"),
    "debt_decrease": ("odeme", -1, "duzeltme", "Borç Azaltma Düzeltmesi"),
    "adjustment_minus": ("odeme", -1, "duzeltme", "Borç Düzeltme (-)"),
    "discount": ("odeme", -1, "iskonto", "Veresiye İskonto"),
    "debt_writeoff": ("odeme", -1, "silme", "Borç Silme / Vazgeçme"),
}


def _normalize_dt(val: Optional[str]) -> str:
    if not val or not str(val).strip():
        return get_turkey_now_str()
    s = str(val).strip().replace("T", " ")
    if "." in s:
        s = s.split(".")[0]
    if len(s) == 10:
        s += " 12:00:00"
    return s[:19]


def _normalize_tr_phone(phone: Optional[str]) -> str:
    digits = re.sub(r"\D+", "", str(phone or ""))
    if not digits:
        return ""
    if digits.startswith("90") and len(digits) == 12:
        return digits
    if digits.startswith("0") and len(digits) == 11:
        return "9" + digits
    if len(digits) == 10 and digits.startswith("5"):
        return "90" + digits
    return digits


def _get_customer_balance_kurus(conn, customer_id: int) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(signed_kurus), 0) AS bal
        FROM credit_transactions
        WHERE customer_id = ? AND COALESCE(status, 'active') != 'cancelled'
        """,
        (int(customer_id),),
    ).fetchone()
    return int(row["bal"] or 0) if row else 0


class VeresiyeAdminService:
    def __init__(self, cloud_db):
        self.cloud_db = cloud_db

    def update_customer_profile(
        self,
        customer_id: int,
        *,
        name: Optional[str] = None,
        phone: Optional[str] = None,
        note: Optional[str] = None,
        due_date: Optional[str] = None,
        loyalty_opt_in: Optional[bool] = None,
        communication_consent: Optional[bool] = None,
        user_id: Optional[int] = None,
        actor: Optional[Dict[str, Any]] = None,
        device_id: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        with self.cloud_db.db.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM credit_customers WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                (int(customer_id), uid),
            ).fetchone()
            if not row:
                return False, "Cari müşteri bulunamadı!", None

            old_val = dict(row)
            new_name = str(name).strip() if name is not None and str(name).strip() else row["name"]
            new_phone = str(phone).strip() if phone is not None else (row["phone"] or "")
            new_note = str(note).strip() if note is not None else (row["note"] or "")
            new_due = (str(due_date).strip()[:10] or None) if due_date is not None else old_val.get("due_date")
            new_loyalty = int(bool(loyalty_opt_in)) if loyalty_opt_in is not None else int(old_val.get("loyalty_opt_in") or 0)
            new_consent = int(bool(communication_consent)) if communication_consent is not None else int(old_val.get("communication_consent") or 0)

            conn.execute(
                """
                UPDATE credit_customers
                SET name = ?, phone = ?, note = ?, due_date = ?,
                    loyalty_opt_in = ?, communication_consent = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_name, new_phone or None, new_note or None, new_due, new_loyalty, new_consent, now, int(customer_id)),
            )
            updated = dict(conn.execute("SELECT * FROM credit_customers WHERE id = ?", (int(customer_id),)).fetchone())
            log_audit(
                action="CREDIT_CUSTOMER_UPDATE",
                entity_type="credit_customer",
                entity_id=int(customer_id),
                old_value={"name": old_val.get("name"), "phone": old_val.get("phone"), "note": old_val.get("note"), "due_date": old_val.get("due_date")},
                new_value={"name": new_name, "phone": new_phone, "note": new_note, "due_date": new_due},
                reason="Yönetici müşteri profili güncellemesi",
                actor=actor,
                user_id=uid,
                device_id=device_id,
                conn=conn,
            )

        self.cloud_db._sync_doc_to_cloud("credit_customers", f"u{uid}_cc{int(customer_id)}", updated)
        return True, f"'{new_name}' müşteri bilgileri güncellendi.", updated

    def archive_customer(
        self,
        customer_id: int,
        *,
        archive: bool = True,
        reason: str = "",
        user_id: Optional[int] = None,
        actor: Optional[Dict[str, Any]] = None,
        device_id: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        clean_reason = str(reason or "").strip() or ("Müşteri hesabı arşivlendi" if archive else "Müşteri hesabı arşivden çıkarıldı")
        with self.cloud_db.db.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM credit_customers WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                (int(customer_id), uid),
            ).fetchone()
            if not row:
                return False, "Cari müşteri bulunamadı!", None

            bal_k = _get_customer_balance_kurus(conn, int(customer_id))
            conn.execute(
                "UPDATE credit_customers SET is_active = ?, archived_at = ?, updated_at = ? WHERE id = ?",
                (0 if archive else 1, now if archive else None, now, int(customer_id)),
            )
            updated = dict(conn.execute("SELECT * FROM credit_customers WHERE id = ?", (int(customer_id),)).fetchone())
            log_audit(
                action="CREDIT_CUSTOMER_ARCHIVE" if archive else "CREDIT_CUSTOMER_UNARCHIVE",
                entity_type="credit_customer",
                entity_id=int(customer_id),
                old_value={"is_active": row["is_active"], "balance": from_kurus(bal_k)},
                new_value={"is_active": 0 if archive else 1, "archived_at": now if archive else None},
                reason=clean_reason,
                actor=actor,
                user_id=uid,
                device_id=device_id,
                conn=conn,
            )

        self.cloud_db._sync_doc_to_cloud("credit_customers", f"u{uid}_cc{int(customer_id)}", updated)
        msg = f"'{row['name']}' hesabı arşivlendi (geçmiş kayıtlar korundu)." if archive else f"'{row['name']}' hesabı yeniden aktifleştirildi."
        return True, msg, updated

    def merge_customers(
        self,
        source_customer_id: int,
        target_customer_id: int,
        *,
        reason: str = "",
        user_id: Optional[int] = None,
        actor: Optional[Dict[str, Any]] = None,
        device_id: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """İki müşteri hesabını eski kayıtları silmeden denetlenebilir transfer hareketleriyle birleştirir."""
        if int(source_customer_id) == int(target_customer_id):
            return False, "Kaynak ve hedef müşteri aynı olamaz!", None
        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        act = actor or {"name": "Patron", "role": "patron", "user_id": uid}
        created_by = str(act.get("name") or "Patron")
        created_by_role = normalize_role(act.get("role"))
        clean_reason = str(reason or "").strip() or "Yönetici hesap birleştirme"

        created_txs: List[Dict[str, Any]] = []
        with self.cloud_db.db.get_connection() as conn:
            src = conn.execute(
                "SELECT * FROM credit_customers WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                (int(source_customer_id), uid),
            ).fetchone()
            dst = conn.execute(
                "SELECT * FROM credit_customers WHERE id = ? AND (user_id = ? OR user_id IS NULL) AND is_active = 1",
                (int(target_customer_id), uid),
            ).fetchone()
            if not src or not dst:
                return False, "Kaynak veya hedef aktif müşteri bulunamadı!", None

            src_bal_k = _get_customer_balance_kurus(conn, int(source_customer_id))
            dst_bal_k = _get_customer_balance_kurus(conn, int(target_customer_id))

            # Mevcut bakiye varsa sıfırlayıcı + aktarıcı ledger hareketleri oluştur (fiziksel silme YOK!)
            if src_bal_k != 0:
                abs_k = abs(src_bal_k)
                # Kaynak hesapta bakiyeyi 0'a çeken hareket
                src_tx_type = "odeme" if src_bal_k > 0 else "borc"
                src_signed = -src_bal_k
                u1 = str(uuid.uuid4())
                c1 = conn.execute(
                    """
                    INSERT INTO credit_transactions (
                        user_id, customer_id, sale_id, tx_type, payment_method,
                        amount_kurus, signed_kurus, description, product_summary,
                        tx_date, status, created_by, created_by_role, created_at,
                        tx_uuid, entry_subtype, prev_balance_kurus, new_balance_kurus,
                        edit_reason, device_id, original_created_at
                    ) VALUES (?, ?, NULL, ?, 'duzeltme', ?, ?, ?, 'Hesap Birleştirme Transferi', ?, 'active', ?, ?, ?, ?, 'merge_transfer_out', ?, 0, ?, ?, ?)
                    """,
                    (
                        uid, int(source_customer_id), src_tx_type, abs_k, src_signed,
                        f"Hesap Birleştirme Çıkışı → {dst['name']} (#{dst['id']})",
                        now, created_by, created_by_role, now, u1, src_bal_k, clean_reason, device_id, now,
                    ),
                )
                created_txs.append(dict(conn.execute("SELECT * FROM credit_transactions WHERE id = ?", (c1.lastrowid,)).fetchone()))

                # Hedef hesapta bakiyeyi ekleyen hareket
                dst_tx_type = "borc" if src_bal_k > 0 else "odeme"
                dst_signed = src_bal_k
                new_dst_bal = dst_bal_k + src_bal_k
                u2 = str(uuid.uuid4())
                c2 = conn.execute(
                    """
                    INSERT INTO credit_transactions (
                        user_id, customer_id, sale_id, linked_tx_id, tx_type, payment_method,
                        amount_kurus, signed_kurus, description, product_summary,
                        tx_date, status, created_by, created_by_role, created_at,
                        tx_uuid, entry_subtype, prev_balance_kurus, new_balance_kurus,
                        edit_reason, device_id, original_created_at
                    ) VALUES (?, ?, NULL, ?, ?, 'duzeltme', ?, ?, ?, 'Hesap Birleştirme Devri', ?, 'active', ?, ?, ?, ?, 'merge_transfer_in', ?, ?, ?, ?, ?)
                    """,
                    (
                        uid, int(target_customer_id), c1.lastrowid, dst_tx_type, abs_k, dst_signed,
                        f"Hesap Birleştirme Devri ← {src['name']} (#{src['id']})",
                        now, created_by, created_by_role, now, u2, dst_bal_k, new_dst_bal, clean_reason, device_id, now,
                    ),
                )
                created_txs.append(dict(conn.execute("SELECT * FROM credit_transactions WHERE id = ?", (c2.lastrowid,)).fetchone()))

            # Kaynak müşteriyi arşivle ve merged_into_id işaretle (fiziksel silme yok!)
            conn.execute(
                """
                UPDATE credit_customers
                SET is_active = 0, archived_at = ?, merged_into_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, int(target_customer_id), now, int(source_customer_id)),
            )
            updated_src = dict(conn.execute("SELECT * FROM credit_customers WHERE id = ?", (int(source_customer_id),)).fetchone())
            final_dst_bal = _get_customer_balance_kurus(conn, int(target_customer_id))

            log_audit(
                action="CREDIT_CUSTOMERS_MERGE",
                entity_type="credit_customer",
                entity_id=f"{source_customer_id}->{target_customer_id}",
                old_value={"source_id": int(source_customer_id), "source_name": src["name"], "source_balance": from_kurus(src_bal_k), "target_balance": from_kurus(dst_bal_k)},
                new_value={"target_id": int(target_customer_id), "target_name": dst["name"], "new_target_balance": from_kurus(final_dst_bal)},
                reason=clean_reason,
                actor=act,
                user_id=uid,
                device_id=device_id,
                conn=conn,
            )

        self.cloud_db._sync_doc_to_cloud("credit_customers", f"u{uid}_cc{int(source_customer_id)}", updated_src)
        for tx in created_txs:
            self.cloud_db._sync_doc_to_cloud("credit_transactions", f"u{uid}_ct{tx['id']}", tx)

        return True, f"'{src['name']}' hesabı '{dst['name']}' hesabına birleştirildi (aktarılan bakiye: {from_kurus(src_bal_k):.2f} ₺).", {
            "source_customer_id": int(source_customer_id),
            "target_customer_id": int(target_customer_id),
            "transferred_amount": from_kurus(src_bal_k),
            "new_target_balance": from_kurus(final_dst_bal),
        }

    def add_debt_adjustment(
        self,
        customer_id: int,
        *,
        adjustment_type: str,
        amount: float,
        reason: str,
        tx_date: Optional[str] = None,
        due_date: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        user_id: Optional[int] = None,
        actor: Optional[Dict[str, Any]] = None,
        device_id: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Yönetici için manuel borç ekleme, borç azaltma, iskonto, borç silme veya düzeltme.

        Kasa nakit/POS toplamını ve ürün stoklarını KESİNLİKLE değiştirmez!
        """
        adj_key = str(adjustment_type or "").strip().lower()
        if adj_key not in ADJUSTMENT_SUBTYPES:
            return False, f"Geçersiz düzenleme türü! İzin verilenler: {', '.join(sorted(ADJUSTMENT_SUBTYPES.keys()))}", None

        clean_reason = str(reason or "").strip()
        if len(clean_reason) < 3:
            return False, "Borç düzenleme nedeni en az 3 karakter olmalıdır!", None

        target_or_amt_k = to_kurus(amount)
        if adj_key == "set_balance":
            if target_or_amt_k < 0:
                return False, "Hedef bakiye negatif olamaz!", None
        elif target_or_amt_k <= 0:
            return False, "Düzenleme tutarı 0'dan büyük olmalıdır!", None

        tx_type, sign, pm_tag, default_label = ADJUSTMENT_SUBTYPES[adj_key]
        amt_k = target_or_amt_k
        signed_k = sign * amt_k

        uid = self.cloud_db._resolve_user_id(user_id)
        eff_date = _normalize_dt(tx_date)
        orig_now = get_turkey_now_str()
        act = actor or {"name": "Patron", "role": "patron", "user_id": uid}
        created_by = str(act.get("name") or "Patron")
        created_by_role = normalize_role(act.get("role"))
        idem_key = str(idempotency_key or "").strip() or None
        tx_uuid = idem_key or str(uuid.uuid4())
        clean_due = (str(due_date).strip()[:10] or None) if due_date else None

        with self.cloud_db.db.get_connection() as conn:
            if idem_key:
                dup = conn.execute(
                    "SELECT * FROM credit_transactions WHERE idempotency_key = ? LIMIT 1",
                    (idem_key,),
                ).fetchone()
                if dup:
                    return True, "Bu düzenleme kaydı daha önce işlenmiş (mükerrer işlem engellendi).", {
                        "id": dup["id"],
                        "deduplicated": True,
                        "new_balance": from_kurus(_get_customer_balance_kurus(conn, int(customer_id))),
                    }

            cust = conn.execute(
                "SELECT * FROM credit_customers WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                (int(customer_id), uid),
            ).fetchone()
            if not cust:
                return False, "Cari müşteri bulunamadı!", None

            prev_bal_k = _get_customer_balance_kurus(conn, int(customer_id))
            if adj_key == "set_balance":
                delta_k = target_or_amt_k - prev_bal_k
                if delta_k == 0:
                    return True, f"'{cust['name']}' bakiyesi zaten {from_kurus(prev_bal_k):.2f} ₺.", {
                        "customer_id": int(customer_id),
                        "unchanged": True,
                        "new_balance": from_kurus(prev_bal_k),
                    }
                tx_type = "borc" if delta_k > 0 else "odeme"
                amt_k = abs(delta_k)
                signed_k = delta_k
                pm_tag = "duzeltme"
                new_bal_k = target_or_amt_k
                desc = f"{default_label} ({from_kurus(prev_bal_k):.2f} ₺ → {from_kurus(new_bal_k):.2f} ₺) — {clean_reason}"
            else:
                new_bal_k = prev_bal_k + signed_k
                desc = f"{default_label} — {clean_reason}"

            cur = conn.execute(
                """
                INSERT INTO credit_transactions (
                    user_id, customer_id, sale_id, tx_type, payment_method,
                    amount_kurus, signed_kurus, description, product_summary,
                    tx_date, status, created_by, created_by_role, created_at,
                    tx_uuid, entry_subtype, prev_balance_kurus, new_balance_kurus,
                    edit_reason, device_id, original_created_at, due_date, idempotency_key
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid, int(customer_id), tx_type, pm_tag,
                    amt_k, signed_k, desc, default_label,
                    eff_date, created_by, created_by_role, orig_now,
                    tx_uuid, adj_key, prev_bal_k, new_bal_k,
                    clean_reason, device_id, orig_now, clean_due, idem_key,
                ),
            )
            tx_id = cur.lastrowid

            if clean_due:
                conn.execute(
                    "UPDATE credit_customers SET due_date = ?, updated_at = ? WHERE id = ?",
                    (clean_due, orig_now, int(customer_id)),
                )

            tx_record = dict(conn.execute("SELECT * FROM credit_transactions WHERE id = ?", (tx_id,)).fetchone())
            log_audit(
                action=f"CREDIT_{adj_key.upper()}",
                entity_type="credit_transaction",
                entity_id=tx_id,
                old_value={"customer_id": int(customer_id), "customer_name": cust["name"], "balance": from_kurus(prev_bal_k)},
                new_value={
                    "tx_id": tx_id,
                    "tx_uuid": tx_uuid,
                    "adjustment_type": adj_key,
                    "amount": from_kurus(amt_k),
                    "signed_amount": from_kurus(signed_k),
                    "new_balance": from_kurus(new_bal_k),
                    "tx_date": eff_date,
                    "due_date": clean_due,
                },
                reason=clean_reason,
                actor=act,
                user_id=uid,
                device_id=device_id,
                conn=conn,
            )

        self.cloud_db._sync_doc_to_cloud("credit_transactions", f"u{uid}_ct{tx_id}", tx_record)
        return True, f"'{cust['name']}' için {default_label} ({from_kurus(amt_k):.2f} ₺) işlendi. Yeni bakiye: {from_kurus(new_bal_k):.2f} ₺.", {
            "id": tx_id,
            "tx_uuid": tx_uuid,
            "customer_id": int(customer_id),
            "customer_name": cust["name"],
            "adjustment_type": adj_key,
            "amount": from_kurus(amt_k),
            "prev_balance": from_kurus(prev_bal_k),
            "new_balance": from_kurus(new_bal_k),
            "tx_date": eff_date,
        }

    def edit_transaction(
        self,
        tx_id: int,
        *,
        new_tx_date: Optional[str] = None,
        new_amount: Optional[float] = None,
        new_payment_method: Optional[str] = None,
        reason: str = "",
        user_id: Optional[int] = None,
        actor: Optional[Dict[str, Any]] = None,
        device_id: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """İşlem tarihini orijinal oluşturma zamanını koruyarak düzenler; tutar değişikliğinde
        eski tahsilatı iptal edip yeni düzeltilmiş kayıt oluşturur (fiziksel silme/üzerine yazma yok!)."""
        clean_reason = str(reason or "").strip()
        if len(clean_reason) < 3:
            return False, "Düzenleme nedeni en az 3 karakter olmalıdır!", None

        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        act = actor or {"name": "Patron", "role": "patron", "user_id": uid}
        actor_name = str(act.get("name") or "Patron")
        actor_role = normalize_role(act.get("role"))

        with self.cloud_db.db.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM credit_transactions WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                (int(tx_id), uid),
            ).fetchone()
            if not row:
                return False, "Veresiye hareketi bulunamadı!", None
            if str(row["status"] or "active") == "cancelled":
                return False, "İptal edilmiş hareket düzenlenemez!", None

            old_dict = dict(row)
            orig_created = old_dict.get("original_created_at") or old_dict.get("created_at") or now
            eff_date = _normalize_dt(new_tx_date) if new_tx_date else old_dict["tx_date"]

            # Sadece tarih değişikliği
            if new_amount is None and not new_payment_method:
                conn.execute(
                    """
                    UPDATE credit_transactions
                    SET tx_date = ?, original_created_at = COALESCE(original_created_at, created_at),
                        edit_reason = ?
                    WHERE id = ?
                    """,
                    (eff_date, clean_reason, int(tx_id)),
                )
                updated = dict(conn.execute("SELECT * FROM credit_transactions WHERE id = ?", (int(tx_id),)).fetchone())
                log_audit(
                    action="CREDIT_TX_DATE_EDIT",
                    entity_type="credit_transaction",
                    entity_id=int(tx_id),
                    old_value={"tx_date": old_dict["tx_date"], "original_created_at": orig_created},
                    new_value={"tx_date": eff_date, "original_created_at": orig_created},
                    reason=clean_reason,
                    actor=act,
                    user_id=uid,
                    device_id=device_id,
                    conn=conn,
                )
                self.cloud_db._sync_doc_to_cloud("credit_transactions", f"u{uid}_ct{int(tx_id)}", updated)
                return True, "İşlem tarihi güncellendi (orijinal kayıt zamanı korundu).", updated

            # Tutar veya ödeme yöntemi düzeltmesi: yalnızca tahsilat veya manuel düzeltmelerde ters kayıt + yeni kayıt
            if old_dict["sale_id"] is not None:
                return False, "Satışa bağlı borç tutarı doğrudan değiştirilemez; ilgili satışı iptal ediniz veya borç düzeltmesi ekleyiniz.", None

            amt_k = to_kurus(new_amount) if new_amount is not None else int(old_dict["amount_kurus"])
            if amt_k <= 0:
                return False, "Yeni tutar 0'dan büyük olmalıdır!", None

            pm = str(new_payment_method or old_dict["payment_method"] or "nakit").strip().lower()
            if pm == "pos":
                pm = "kart"
            if old_dict["tx_type"] == "tahsilat" and pm not in ("nakit", "kart", "havale"):
                return False, "Tahsilat ödeme türü 'nakit', 'kart' veya 'havale' olmalıdır!", None

            # Eski kaydı iptal et (audit zinciri korunur)
            conn.execute(
                """
                UPDATE credit_transactions
                SET status = 'cancelled', cancelled_at = ?, cancelled_by = ?,
                    cancelled_by_role = ?, cancel_reason = 'Hatalı kayıt düzeltmesi', cancel_note = ?
                WHERE id = ?
                """,
                (now, actor_name, actor_role, clean_reason, int(tx_id)),
            )
            prev_bal_k = _get_customer_balance_kurus(conn, int(old_dict["customer_id"]))
            sign = 1 if int(old_dict["signed_kurus"]) > 0 else -1
            signed_k = sign * amt_k
            new_bal_k = prev_bal_k + signed_k
            new_uuid = str(uuid.uuid4())
            pm_label = "Nakit" if pm == "nakit" else ("Havale/EFT" if pm == "havale" else ("POS" if pm == "kart" else pm))
            desc = f"Düzeltilmiş {old_dict['tx_type'].title()} ({pm_label}) — {clean_reason}"

            cur = conn.execute(
                """
                INSERT INTO credit_transactions (
                    user_id, customer_id, sale_id, linked_tx_id, tx_type, payment_method,
                    amount_kurus, signed_kurus, description, product_summary,
                    tx_date, status, created_by, created_by_role, created_at,
                    tx_uuid, entry_subtype, prev_balance_kurus, new_balance_kurus,
                    edit_reason, device_id, original_created_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, 'correction', ?, ?, ?, ?, ?)
                """,
                (
                    uid, int(old_dict["customer_id"]), int(tx_id), old_dict["tx_type"], pm,
                    amt_k, signed_k, desc, old_dict.get("product_summary") or "Düzeltme",
                    eff_date, actor_name, actor_role, now,
                    new_uuid, prev_bal_k, new_bal_k, clean_reason, device_id, orig_created,
                ),
            )
            new_tx_id = cur.lastrowid
            new_tx = dict(conn.execute("SELECT * FROM credit_transactions WHERE id = ?", (new_tx_id,)).fetchone())
            cancelled_old = dict(conn.execute("SELECT * FROM credit_transactions WHERE id = ?", (int(tx_id),)).fetchone())

            log_audit(
                action="CREDIT_TX_CORRECTED",
                entity_type="credit_transaction",
                entity_id=f"{tx_id}->{new_tx_id}",
                old_value={"id": int(tx_id), "amount": from_kurus(int(old_dict["amount_kurus"])), "payment_method": old_dict["payment_method"], "tx_date": old_dict["tx_date"]},
                new_value={"id": new_tx_id, "amount": from_kurus(amt_k), "payment_method": pm, "tx_date": eff_date, "new_balance": from_kurus(new_bal_k)},
                reason=clean_reason,
                actor=act,
                user_id=uid,
                device_id=device_id,
                conn=conn,
            )

        self.cloud_db._sync_doc_to_cloud("credit_transactions", f"u{uid}_ct{int(tx_id)}", cancelled_old)
        self.cloud_db._sync_doc_to_cloud("credit_transactions", f"u{uid}_ct{new_tx_id}", new_tx)
        return True, f"Kayıt ters kayıt + yeni düzeltilmiş hareket (#{new_tx_id}) ile güncellendi.", new_tx

    def get_admin_dashboard(
        self,
        *,
        user_id: Optional[int] = None,
        search: str = "",
        filter_mode: str = "all",  # all | debtors | overdue | archived
        sort_by: str = "balance_desc",  # balance_desc | balance_asc | name_asc | last_tx_desc | due_date_asc
    ) -> Dict[str, Any]:
        """Yönetici mobil/masaüstü veresiye ekranı için kapsamlı özet, filtreleme ve sıralama."""
        uid = self.cloud_db._resolve_user_id(user_id)
        now_dt = get_turkey_now()
        today_str = now_dt.strftime("%Y-%m-%d")
        week_start = (now_dt - timedelta(days=now_dt.weekday())).strftime("%Y-%m-%d")
        month_start = now_dt.strftime("%Y-%m-01")

        with self.cloud_db.db.get_connection() as conn:
            base_where = "(c.user_id = ? OR c.user_id IS NULL)"
            if filter_mode == "archived":
                base_where += " AND c.is_active = 0"
            else:
                base_where += " AND c.is_active = 1"

            params: List[Any] = [uid]
            if search and str(search).strip():
                s = f"%{str(search).strip().lower()}%"
                base_where += " AND (LOWER(c.name) LIKE ? OR COALESCE(c.phone, '') LIKE ? OR LOWER(COALESCE(c.note, '')) LIKE ?)"
                params.extend([s, s, s])

            rows = conn.execute(
                f"""
                SELECT
                    c.id, c.name, c.phone, c.note, c.is_active, c.created_at,
                    c.due_date, c.archived_at, c.merged_into_id, c.loyalty_opt_in, c.communication_consent,
                    COALESCE(SUM(CASE WHEN COALESCE(t.status, 'active') != 'cancelled' THEN t.signed_kurus ELSE 0 END), 0) AS balance_kurus,
                    COALESCE(SUM(CASE WHEN COALESCE(t.status, 'active') != 'cancelled' AND t.signed_kurus > 0 THEN t.amount_kurus ELSE 0 END), 0) AS total_debt_kurus,
                    COALESCE(SUM(CASE WHEN COALESCE(t.status, 'active') != 'cancelled' AND t.signed_kurus < 0 THEN t.amount_kurus ELSE 0 END), 0) AS total_paid_kurus,
                    MAX(CASE WHEN COALESCE(t.status, 'active') != 'cancelled' THEN t.tx_date ELSE NULL END) AS last_tx_date,
                    MAX(CASE WHEN COALESCE(t.status, 'active') != 'cancelled' AND t.tx_type = 'tahsilat' THEN t.tx_date ELSE NULL END) AS last_payment_date
                FROM credit_customers c
                LEFT JOIN credit_transactions t ON t.customer_id = c.id
                WHERE {base_where}
                GROUP BY c.id
                """,
                params,
            ).fetchall()

            # Tahsilat KPI'ları (gerçek tahsilatlar: tx_type = 'tahsilat', borç düzeltmesi/iskonto DAHİL DEĞİL!)
            col_kpis = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN substr(tx_date, 1, 10) = ? THEN amount_kurus ELSE 0 END), 0) AS today_k,
                    COALESCE(SUM(CASE WHEN substr(tx_date, 1, 10) >= ? THEN amount_kurus ELSE 0 END), 0) AS week_k,
                    COALESCE(SUM(CASE WHEN substr(tx_date, 1, 10) >= ? THEN amount_kurus ELSE 0 END), 0) AS month_k
                FROM credit_transactions
                WHERE (user_id = ? OR user_id IS NULL)
                  AND tx_type = 'tahsilat'
                  AND COALESCE(status, 'active') != 'cancelled'
                """,
                (today_str, week_start, month_start, uid),
            ).fetchone()

            recent_txs = conn.execute(
                """
                SELECT t.id, t.customer_id, c.name AS customer_name, t.tx_type, t.entry_subtype,
                       t.payment_method, t.amount_kurus, t.signed_kurus, t.description,
                       t.tx_date, t.status, t.created_by, t.created_by_role, t.edit_reason
                FROM credit_transactions t
                JOIN credit_customers c ON c.id = t.customer_id
                WHERE (t.user_id = ? OR t.user_id IS NULL)
                ORDER BY t.id DESC
                LIMIT 25
                """,
                (uid,),
            ).fetchall()

        customers: List[Dict[str, Any]] = []
        total_receivable_k = 0
        total_customer_credit_k = 0
        overdue_total_k = 0
        overdue_count = 0
        debtor_count = 0

        for r in rows:
            bal_k = int(r["balance_kurus"] or 0)
            due = r["due_date"]
            is_overdue = bool(due and bal_k > 0 and str(due)[:10] < today_str)
            if r["is_active"] == 1:
                if bal_k > 0:
                    total_receivable_k += bal_k
                    debtor_count += 1
                    if is_overdue:
                        overdue_total_k += bal_k
                        overdue_count += 1
                elif bal_k < 0:
                    total_customer_credit_k += abs(bal_k)

            item = {
                "id": r["id"],
                "name": r["name"],
                "phone": r["phone"] or "",
                "note": r["note"] or "",
                "is_active": int(r["is_active"]),
                "due_date": due,
                "is_overdue": is_overdue,
                "archived_at": r["archived_at"],
                "merged_into_id": r["merged_into_id"],
                "loyalty_opt_in": bool(r["loyalty_opt_in"]),
                "communication_consent": bool(r["communication_consent"]),
                "created_at": r["created_at"],
                "last_tx_date": r["last_tx_date"],
                "last_payment_date": r["last_payment_date"],
                "balance_kurus": bal_k,
                "balance": from_kurus(bal_k),
                "total_debt": from_kurus(int(r["total_debt_kurus"] or 0)),
                "total_paid": from_kurus(int(r["total_paid_kurus"] or 0)),
                "balance_status": "borclu" if bal_k > 0 else ("alacakli" if bal_k < 0 else "kapali"),
            }
            if filter_mode == "debtors" and bal_k <= 0:
                continue
            if filter_mode == "overdue" and not is_overdue:
                continue
            customers.append(item)

        if sort_by == "balance_asc":
            customers.sort(key=lambda x: (x["balance_kurus"], x["name"].lower()))
        elif sort_by == "name_asc":
            customers.sort(key=lambda x: x["name"].lower())
        elif sort_by == "last_tx_desc":
            customers.sort(key=lambda x: (x["last_tx_date"] or ""), reverse=True)
        elif sort_by == "due_date_asc":
            customers.sort(key=lambda x: (0 if x["due_date"] else 1, x["due_date"] or "9999-99-99", -x["balance_kurus"]))
        else:
            customers.sort(key=lambda x: (-x["balance_kurus"], x["name"].lower()))

        top_debtors = sorted([c for c in customers if c["balance_kurus"] > 0], key=lambda x: -x["balance_kurus"])[:5]

        return {
            "summary": {
                "total_receivable": from_kurus(total_receivable_k),
                "total_customer_credit": from_kurus(total_customer_credit_k),
                "net_receivable": from_kurus(total_receivable_k - total_customer_credit_k),
                "today_collections": from_kurus(int(col_kpis["today_k"] or 0)),
                "week_collections": from_kurus(int(col_kpis["week_k"] or 0)),
                "month_collections": from_kurus(int(col_kpis["month_k"] or 0)),
                "overdue_total": from_kurus(overdue_total_k),
                "overdue_count": overdue_count,
                "debtor_count": debtor_count,
                "customer_count": len(customers),
            },
            "top_debtors": top_debtors,
            "customers": customers,
            "recent_transactions": [
                {
                    **dict(t),
                    "amount": from_kurus(int(t["amount_kurus"] or 0)),
                    "signed_amount": from_kurus(int(t["signed_kurus"] or 0)),
                }
                for t in recent_txs
            ],
        }

    def build_whatsapp_reminder(
        self,
        customer_id: int,
        *,
        custom_message: Optional[str] = None,
        user_id: Optional[int] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """WhatsApp ödeme hatırlatma metni ve güvenli wa.me bağlantısı üretir (ASLA otomatik göndermez!)."""
        detail = self.cloud_db.get_credit_customer_detail(customer_id=customer_id, user_id=user_id)
        if not detail:
            return False, "Müşteri bulunamadı!", None
        cust = detail["customer"]
        bal = float(cust.get("balance") or 0.0)
        with self.cloud_db.db.get_connection() as conn:
            row = conn.execute("SELECT due_date FROM credit_customers WHERE id = ?", (int(customer_id),)).fetchone()
            due_date = row["due_date"] if row else None

        due_part = f" Ödeme vadesi: {due_date}." if due_date else ""
        default_msg = (
            f"Merhaba {cust['name']}, Gallus Mama hesabınızda güncel {bal:,.2f} ₺ veresiye bakiyeniz bulunmaktadır."
            f"{due_part} Bilginize sunar, iyi günler dileriz. — Gallus Mama"
        )
        msg_text = str(custom_message).strip() if custom_message and str(custom_message).strip() else default_msg
        norm_phone = _normalize_tr_phone(cust.get("phone"))
        wa_url = f"https://wa.me/{norm_phone}?text={quote(msg_text)}" if norm_phone else f"https://wa.me/?text={quote(msg_text)}"

        return True, "WhatsApp hatırlatma mesajı hazırlandı (onayınız olmadan otomatik gönderilmez).", {
            "customer_id": cust["id"],
            "customer_name": cust["name"],
            "phone": cust.get("phone") or "",
            "normalized_phone": norm_phone,
            "balance": bal,
            "due_date": due_date,
            "message": msg_text,
            "wa_url": wa_url,
            "auto_send": False,
        }

    def export_credit_csv(self, user_id: Optional[int] = None, customer_id: Optional[int] = None) -> str:
        buf = io.StringIO()
        writer = csv.writer(buf)
        if customer_id is not None:
            detail = self.cloud_db.get_credit_customer_detail(customer_id=customer_id, user_id=user_id)
            writer.writerow(["Müşteri", "Tarih", "Tür", "Ödeme Yöntemi", "Açıklama", "Tutar (TL)", "Yürüyen Bakiye (TL)", "Durum", "İşlemi Yapan"])
            if detail:
                cname = detail["customer"]["name"]
                for tx in detail["transactions"]:
                    writer.writerow([
                        cname, tx.get("tx_date"), tx.get("tx_type"), tx.get("payment_method") or "-",
                        tx.get("description"), f"{tx.get('signed_amount', 0):.2f}", f"{tx.get('running_balance', 0):.2f}",
                        tx.get("status"), tx.get("created_by"),
                    ])
        else:
            dash = self.get_admin_dashboard(user_id=user_id)
            writer.writerow(["Müşteri ID", "Müşteri Adı", "Telefon", "Vade Tarihi", "Toplam Borç (TL)", "Toplam Ödenen (TL)", "Güncel Bakiye (TL)", "Son İşlem", "Son Ödeme", "Not"])
            for c in dash["customers"]:
                writer.writerow([
                    c["id"], c["name"], c["phone"], c["due_date"] or "",
                    f"{c['total_debt']:.2f}", f"{c['total_paid']:.2f}", f"{c['balance']:.2f}",
                    c["last_tx_date"] or "", c["last_payment_date"] or "", c["note"],
                ])
        return buf.getvalue()
