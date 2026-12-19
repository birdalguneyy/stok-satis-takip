"""Personel Güvenliği, Yönetici Onayları, Kör Stok Sayımı, Çuval->Kg Dönüşümü,
Gelişmiş Bildirim Tercihleri, Masaüstü Heartbeat ve Gelecek Donanım/AI Olayları Servisi.
(Bölümler: 8, 10, 11, 12, 13, 16, 18)
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import secrets
import threading
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from app.config import (
    TURKEY_TZ,
    get_turkey_now,
    get_turkey_now_str,
    is_real_push_allowed,
)
from app.services.push_service import send_push_to_all
from app.services.security_service import (
    ROLE_CALISAN,
    ROLE_PATRON,
    get_audit_logs,
    log_audit,
    normalize_role,
)

# Bölüm 8 — Yönetici tarafından seçilebilen 18 bildirim olayı
NOTIFICATION_EVENT_CATALOG: Dict[str, Dict[str, Any]] = {
    "staff_login": {"label": "Personel giriş yaptı", "default": True},
    "staff_logout": {"label": "Personel çıkış yaptı", "default": True},
    "cash_session_open": {"label": "Kasa oturumu açıldı", "default": True},
    "midday_close": {"label": "Öğle sonu kapama ve alt çekmece nakit bırakma", "default": True},
    "drawer_limit_transfer": {"label": "600 ₺ kasa limit aşımı ve alt çekmece bütün para aktarımı", "default": True},
    "cash_session_close": {"label": "Kasa oturumu kapatıldı", "default": True},
    "patron_withdraw": {"label": "Patron kasadan nakit aldı", "default": True},
    "expense_added": {"label": "Yeni gider kaydedildi", "default": True},
    "sale_cancelled": {"label": "Satış iptal edildi", "default": True},
    "sale_returned": {"label": "İade gerçekleştirildi", "default": True},
    "price_changed": {"label": "Fiyat değiştirildi", "default": True},
    "manual_discount": {"label": "Manuel indirim uygulandı", "default": True},
    "stock_discrepancy": {"label": "Stok farkı oluştu", "default": True},
    "cash_discrepancy": {"label": "Kasa farkı oluştu", "default": True},
    "credit_sale": {"label": "Veresiye satış gerçekleştirildi", "default": True},
    "credit_collection": {"label": "Veresiye tahsilatı gerçekleştirildi", "default": True},
    "credit_debt_edited": {"label": "Veresiye borcu düzenlendi", "default": True},
    "unauthorized_attempt": {"label": "Yetkisiz işlem denemesi gerçekleşti", "default": True},
    "internet_reconnected": {"label": "İnternet bağlantısı yeniden sağlandı", "default": True},
    "sync_error": {"label": "Senkronizasyon hatası oluştu", "default": True},
    "hardware_disconnected": {"label": "Fiziksel çekmece / kamera bağlantısı kesildi", "default": True},
    "unmatched_product_movement": {"label": "Satışla eşleşmeyen ürün hareketi algılandı", "default": True},
    "shelf_theft_alert": {"label": "Tapo TC71 raf ürün eksilmesi ve 5 dk fişsiz çıkış hırsızlık uyarısı", "default": True},
    "unpaid_exit_alarm": {"label": "Ödemesiz / fişsiz kapı çıkışı bip-bip alarmı", "default": True},
    "product_stolen_alarm": {"label": "Raftan ürün çalınması bip-bip-bip hırsızlık alarmı", "default": True},
    "system_started": {"label": "Sistem / uygulama açıldı bildirimi", "default": True},
}

ALLOWED_AI_MOVEMENTS = {
    "product_taken_from_shelf",
    "product_placed_on_shelf",
    "mama_bag_carried",
    "product_relocated_shelf",
}
IGNORED_AI_HUMAN_ACTIVITIES = {
    "human_walking",
    "human_passing_shelf",
    "human_looking_at_product",
}


def _hash_pin(pin: str, salt: str) -> str:
    return hashlib.scrypt(
        str(pin).encode("utf-8"),
        salt=str(salt).encode("utf-8"),
        n=16384,
        r=8,
        p=1,
        dklen=32,
    ).hex()


class OperationsSecurityService:
    def __init__(self, cloud_db):
        self.cloud_db = cloud_db

    # ════════════════════════════════════════════════════════════════════
    # BÖLÜM 8 — GELİŞMİŞ BİLDİRİM TERCİHLERİ & TEKİL OLAY BİLDİRİMİ
    # ════════════════════════════════════════════════════════════════════
    def get_notification_preferences(self, user_id: Optional[int] = None) -> Dict[str, Any]:
        uid = self.cloud_db._resolve_user_id(user_id)
        overrides: Dict[str, bool] = {}
        with self.cloud_db.db.get_connection() as conn:
            rows = conn.execute(
                "SELECT event_type, enabled FROM notification_preferences WHERE user_id = ?",
                (uid,),
            ).fetchall()
            for r in rows:
                overrides[str(r["event_type"])] = bool(r["enabled"])

        prefs: Dict[str, Dict[str, Any]] = {}
        for key, meta in NOTIFICATION_EVENT_CATALOG.items():
            prefs[key] = {
                "event_type": key,
                "label": meta["label"],
                "enabled": overrides.get(key, meta["default"]),
            }
        return prefs

    def save_notification_preferences(
        self,
        preferences: Dict[str, Any],
        *,
        user_id: Optional[int] = None,
        actor: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        saved_map: Dict[str, bool] = {}
        with self.cloud_db.db.get_connection() as conn:
            for key, val in (preferences or {}).items():
                if key not in NOTIFICATION_EVENT_CATALOG:
                    continue
                enabled = bool(val.get("enabled")) if isinstance(val, dict) else bool(val)
                conn.execute(
                    """
                    INSERT INTO notification_preferences (user_id, event_type, enabled, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id, event_type) DO UPDATE SET enabled = excluded.enabled, updated_at = excluded.updated_at
                    """,
                    (uid, key, 1 if enabled else 0, now),
                )
                saved_map[key] = enabled

            log_audit(
                action="NOTIFICATION_PREFS_UPDATE",
                entity_type="notification_preferences",
                entity_id=f"u{uid}",
                new_value=saved_map,
                reason="Yönetici bildirim tercihlerini güncelledi",
                actor=actor,
                user_id=uid,
                conn=conn,
            )

        self.cloud_db._sync_doc_to_cloud("notification_preferences", f"u{uid}", {"user_id": uid, "preferences": saved_map, "updated_at": now})
        return self.get_notification_preferences(user_id=uid)

    def dispatch_event_notification(
        self,
        *,
        event_type: str,
        title: str,
        body: str,
        url: str = "/",
        tag: Optional[str] = None,
        event_uuid: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        device_id: Optional[str] = None,
        device_timestamp: Optional[str] = None,
        user_id: Optional[int] = None,
        async_send: bool = False,
        coalesce_key: Optional[str] = None,
        coalesce_window_sec: Optional[int] = None,
        is_test_event: bool = False,
    ) -> Dict[str, Any]:
        """Benzersiz event_uuid ile tekil bildirim kaydı açar, ortam/test izolasyonunu,
        tercihi ve tekrarlayan olay birleştirmesini kontrol eder, Web Push iletir."""
        uid = self.cloud_db._resolve_user_id(user_id)
        ev_uuid = str(event_uuid or "").strip() or str(uuid.uuid4())
        ev_type = str(event_type or "system").strip().lower()
        now = get_turkey_now_str()
        clean_tag = str(tag or f"gm-{ev_type}").strip()[:60]
        meta = dict(metadata or {})

        # Heartbeat ve health istekleri ASLA bildirim üretmez
        if ev_type in ("heartbeat", "health", "ping", "desktop_heartbeat"):
            return {"ok": True, "ignored": True, "reason": "heartbeat_health_excluded", "event_uuid": ev_uuid}

        # Test işaretli olaylar gerçek bildirim kuyruğuna / cihazlara gönderilmez
        test_flagged = bool(is_test_event or meta.get("is_test") or meta.get("simulation"))
        if test_flagged:
            return {"ok": True, "blocked_test_event": True, "event_uuid": ev_uuid, "push": {"sent": 0, "mocked": True}}

        # Tekrarlanan hatalı/gürültülü olaylar için otomatik birleştirme penceresi (saniye)
        default_coalesce_windows = {
            "hardware_disconnected": 300,
            "camera_disconnected": 300,
            "sync_error": 300,
            "internet_reconnected": 180,
            "unauthorized_attempt": 120,
            "staff_login": 60,
            "staff_logout": 60,
        }
        eff_window = int(coalesce_window_sec) if coalesce_window_sec is not None else default_coalesce_windows.get(ev_type, 0)
        eff_coalesce = coalesce_key or (f"{ev_type}:{device_id or 'global'}:{clean_tag}" if eff_window > 0 else None)

        with self.cloud_db.db.get_connection() as conn:
            existing = conn.execute(
                "SELECT id, push_sent FROM notification_events WHERE event_uuid = ? LIMIT 1",
                (ev_uuid,),
            ).fetchone()
            if existing:
                return {"ok": True, "deduplicated": True, "event_uuid": ev_uuid, "push_sent": bool(existing["push_sent"])}

            pref_row = conn.execute(
                "SELECT enabled FROM notification_preferences WHERE user_id = ? AND event_type = ?",
                (uid, ev_type),
            ).fetchone()
            default_en = NOTIFICATION_EVENT_CATALOG.get(ev_type, {}).get("default", True)
            should_push = bool(pref_row["enabled"]) if pref_row is not None else bool(default_en)

            conn.execute(
                """
                INSERT INTO notification_events (
                    event_uuid, user_id, event_type, title, body, url, tag,
                    device_id, metadata_json, push_sent, device_timestamp, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    ev_uuid, uid, ev_type, str(title)[:180], str(body)[:900], str(url or "/")[:240],
                    clean_tag, device_id, json.dumps(meta, ensure_ascii=False),
                    device_timestamp or now, now,
                ),
            )

        push_res: Dict[str, Any] = {"sent": 0, "skipped_by_preference": not should_push}

        def _do_push():
            res = send_push_to_all(
                title=str(title),
                body=str(body),
                url=str(url or "/"),
                tag=clean_tag,
                user_id=uid,
                event_id=ev_uuid,
                coalesce_key=eff_coalesce,
                coalesce_window_sec=eff_window,
                is_test_event=test_flagged,
            )
            try:
                with self.cloud_db.db.get_connection() as c2:
                    c2.execute(
                        "UPDATE notification_events SET push_sent = ?, push_result_json = ? WHERE event_uuid = ?",
                        (1 if res.get("sent", 0) > 0 else 0, json.dumps(res, ensure_ascii=False), ev_uuid),
                    )
            except Exception:
                pass
            return res

        if should_push:
            # Test / development ortamında arka plan thread'i başlatma (patch kaçışını ve gerçek gönderimi engeller)
            if async_send and is_real_push_allowed():
                threading.Thread(target=_do_push, daemon=True).start()
                push_res = {"queued_async": True}
            else:
                push_res = _do_push()

        return {
            "ok": True,
            "deduplicated": bool(push_res.get("deduplicated", False)),
            "coalesced": bool(push_res.get("coalesced", False)),
            "event_uuid": ev_uuid,
            "event_type": ev_type,
            "preference_enabled": should_push,
            "push": push_res,
        }

    def list_notification_history(self, user_id: Optional[int] = None, limit: int = 50) -> List[Dict[str, Any]]:
        uid = self.cloud_db._resolve_user_id(user_id)
        safe_limit = max(1, min(int(limit or 50), 200))
        with self.cloud_db.db.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM notification_events
                WHERE (user_id = ? OR user_id IS NULL)
                ORDER BY id DESC LIMIT ?
                """,
                (uid, safe_limit),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["metadata"] = json.loads(d.get("metadata_json") or "{}")
            except Exception:
                d["metadata"] = {}
            out.append(d)
        return out

    # ════════════════════════════════════════════════════════════════════
    # BÖLÜM 10 — BİREYSEL PERSONEL HESAPLARI, OTURUMLAR & YÖNETİCİ ONAYI
    # ════════════════════════════════════════════════════════════════════
    def get_security_policy(self, key: str, default: str = "false", user_id: Optional[int] = None) -> str:
        uid = self.cloud_db._resolve_user_id(user_id)
        with self.cloud_db.db.get_connection() as conn:
            row = conn.execute(
                "SELECT policy_val FROM security_policies WHERE user_id = ? AND policy_key = ?",
                (uid, key),
            ).fetchone()
            return str(row["policy_val"]) if row else default

    def set_security_policy(
        self,
        key: str,
        value: str,
        *,
        user_id: Optional[int] = None,
        actor: Optional[Dict[str, Any]] = None,
    ) -> None:
        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        with self.cloud_db.db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO security_policies (user_id, policy_key, policy_val, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, policy_key) DO UPDATE SET policy_val = excluded.policy_val, updated_at = excluded.updated_at
                """,
                (uid, key, str(value), now),
            )
            log_audit(
                action="SECURITY_POLICY_UPDATE",
                entity_type="security_policy",
                entity_id=key,
                new_value={"policy_key": key, "policy_val": str(value)},
                reason="Yönetici güvenlik politikasını güncelledi",
                actor=actor,
                user_id=uid,
                conn=conn,
            )
        self.cloud_db._sync_doc_to_cloud(
            "security_policies",
            f"u{uid}_{key}",
            {"user_id": uid, "policy_key": key, "policy_val": str(value), "updated_at": now},
        )

    def list_staff_accounts(self, user_id: Optional[int] = None) -> Dict[str, Any]:
        uid = self.cloud_db._resolve_user_id(user_id)
        with self.cloud_db.db.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT id, user_id, full_name, username, role, is_active,
                       can_create_credit_customer, last_login_at, last_logout_at, created_at
                FROM staff_accounts
                WHERE (user_id = ? OR user_id IS NULL)
                ORDER BY is_active DESC, full_name ASC
                """,
                (uid,),
            ).fetchall()
            sessions = conn.execute(
                """
                SELECT * FROM staff_sessions
                WHERE (user_id = ? OR user_id IS NULL)
                ORDER BY id DESC LIMIT 40
                """,
                (uid,),
            ).fetchall()
        disallow_shared = self.get_security_policy("disallow_shared_staff_login", "false", user_id=uid).lower() == "true"
        return {
            "accounts": [dict(r) for r in rows],
            "sessions": [dict(s) for s in sessions],
            "disallow_shared_staff_login": disallow_shared,
        }

    def create_staff_account(
        self,
        *,
        full_name: str,
        username: str,
        pin: str,
        role: str = ROLE_CALISAN,
        can_create_credit_customer: bool = True,
        user_id: Optional[int] = None,
        actor: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        clean_name = str(full_name or "").strip()
        clean_user = str(username or "").strip().lower()
        clean_pin = str(pin or "").strip()
        norm_role = normalize_role(role)
        if not clean_name or not clean_user:
            return False, "Personel adı ve kullanıcı adı zorunludur!", None
        if len(clean_pin) < 4 or not clean_pin.isdigit():
            return False, "Personel PIN kodu en az 4 rakamdan oluşmalıdır!", None

        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        salt = secrets.token_hex(16)
        p_hash = _hash_pin(clean_pin, salt)

        try:
            with self.cloud_db.db.get_connection() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO staff_accounts (
                        user_id, full_name, username, pin_hash, pin_salt, role,
                        is_active, can_create_credit_customer, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (uid, clean_name, clean_user, p_hash, salt, norm_role, 1 if can_create_credit_customer else 0, now, now),
                )
                sid = cur.lastrowid
                rec = dict(conn.execute(
                    "SELECT id, user_id, full_name, username, role, is_active, can_create_credit_customer, created_at FROM staff_accounts WHERE id = ?",
                    (sid,),
                ).fetchone())
                log_audit(
                    action="STAFF_ACCOUNT_CREATE",
                    entity_type="staff_account",
                    entity_id=sid,
                    new_value={"full_name": clean_name, "username": clean_user, "role": norm_role, "can_create_credit_customer": bool(can_create_credit_customer)},
                    reason="Bireysel personel hesabı oluşturuldu",
                    actor=actor,
                    user_id=uid,
                    conn=conn,
                )
        except Exception as exc:
            return False, f"Personel hesabı oluşturulamadı (kullanıcı adı zaten kayıtlı olabilir): {exc}", None

        self.cloud_db._sync_doc_to_cloud(
            "staff_accounts",
            f"u{uid}_{clean_user}",
            {
                "id": rec["id"],
                "user_id": uid,
                "full_name": clean_name,
                "username": clean_user,
                "pin_hash": p_hash,
                "pin_salt": salt,
                "role": norm_role,
                "is_active": 1,
                "can_create_credit_customer": 1 if can_create_credit_customer else 0,
                "created_at": now,
                "updated_at": now,
            },
        )
        return True, f"'{clean_name}' için bireysel personel hesabı oluşturuldu.", rec

    def verify_staff_pin(self, pin: str, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        clean_pin = str(pin or "").strip()
        if not clean_pin:
            return None
        uid = self.cloud_db._resolve_user_id(user_id)
        with self.cloud_db.db.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM staff_accounts WHERE (user_id = ? OR user_id IS NULL) AND is_active = 1",
                (uid,),
            ).fetchall()
        for r in rows:
            calc = _hash_pin(clean_pin, r["pin_salt"])
            if secrets.compare_digest(calc, r["pin_hash"]):
                return {
                    "id": r["id"],
                    "full_name": r["full_name"],
                    "username": r["username"],
                    "role": normalize_role(r["role"]),
                    "can_create_credit_customer": bool(r["can_create_credit_customer"]),
                }
        return None

    def record_staff_login(
        self,
        *,
        staff_name: str,
        role: str,
        staff_id: Optional[int] = None,
        device_id: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_id: Optional[int] = None,
    ) -> int:
        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        with self.cloud_db.db.get_connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO staff_sessions (user_id, staff_id, staff_name, role, device_id, ip_address, login_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, staff_id, staff_name, normalize_role(role), device_id, ip_address, now),
            )
            if staff_id:
                conn.execute("UPDATE staff_accounts SET last_login_at = ? WHERE id = ?", (now, int(staff_id)))
            return int(cur.lastrowid)

    def record_staff_logout(
        self,
        *,
        staff_name: str,
        role: str,
        device_id: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_id: Optional[int] = None,
        actor: Optional[Dict[str, Any]] = None,
    ) -> None:
        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        with self.cloud_db.db.get_connection() as conn:
            row = conn.execute(
                """
                SELECT id, staff_id FROM staff_sessions
                WHERE (user_id = ? OR user_id IS NULL) AND staff_name = ? AND logout_at IS NULL
                ORDER BY id DESC LIMIT 1
                """,
                (uid, staff_name),
            ).fetchone()
            if row:
                conn.execute("UPDATE staff_sessions SET logout_at = ? WHERE id = ?", (now, int(row["id"])))
                if row["staff_id"]:
                    conn.execute("UPDATE staff_accounts SET last_logout_at = ? WHERE id = ?", (now, int(row["staff_id"])))
            log_audit(
                action="AUTH_LOGOUT",
                entity_type="security",
                entity_id="session",
                new_value={"staff_name": staff_name, "role": normalize_role(role), "logout_at": now},
                reason="Kullanıcı oturumu kapatıldı",
                actor=actor or {"name": staff_name, "role": role},
                user_id=uid,
                ip_address=ip_address,
                device_id=device_id,
                conn=conn,
            )

    def create_approval_request(
        self,
        *,
        action_type: str,
        entity_type: str,
        entity_id: Any,
        title: str,
        reason: str,
        payload: Optional[Dict[str, Any]] = None,
        actor: Optional[Dict[str, Any]] = None,
        device_id: Optional[str] = None,
        user_id: Optional[int] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        clean_reason = str(reason or "").strip()
        if len(clean_reason) < 3:
            return False, "Onay talebi için en az 3 karakterlik açıklama/neden zorunludur!", None
        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        req_uuid = str(uuid.uuid4())
        act = actor or {"name": "Çalışan", "role": ROLE_CALISAN}
        req_by = str(act.get("name") or "Çalışan")
        req_role = normalize_role(act.get("role"))

        with self.cloud_db.db.get_connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO approval_requests (
                    request_uuid, user_id, action_type, entity_type, entity_id,
                    title, payload_json, reason, requested_by, requested_by_role,
                    device_id, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    req_uuid, uid, str(action_type).strip().lower(), str(entity_type).strip().lower(),
                    str(entity_id) if entity_id is not None else None,
                    str(title or action_type)[:160], json.dumps(payload or {}, ensure_ascii=False),
                    clean_reason, req_by, req_role, device_id, now,
                ),
            )
            rid = cur.lastrowid
            rec = dict(conn.execute("SELECT * FROM approval_requests WHERE id = ?", (rid,)).fetchone())
            log_audit(
                action="APPROVAL_REQUEST_CREATE",
                entity_type="approval_request",
                entity_id=req_uuid,
                new_value={"id": rid, "action_type": action_type, "entity_type": entity_type, "entity_id": entity_id, "title": title},
                reason=clean_reason,
                actor=act,
                user_id=uid,
                device_id=device_id,
                conn=conn,
            )

        self.cloud_db._sync_doc_to_cloud("approval_requests", f"u{uid}_apr{rid}", rec)
        self.dispatch_event_notification(
            event_type="unauthorized_attempt" if action_type == "unauthorized" else "sale_cancelled",
            title=f"🛡️ Yönetici Onayı Gerekli: {title}",
            body=f"Talep eden: {req_by} | İşlem: {action_type} | Neden: {clean_reason}",
            url=f"/?open=approvals&id={rid}",
            tag=f"approval-{rid}",
            event_uuid=f"approval-req-{req_uuid}",
            metadata={"approval_id": rid, "request_uuid": req_uuid, "action_type": action_type},
            device_id=device_id,
            user_id=uid,
            async_send=True,
        )
        return True, "Yönetici onay talebi oluşturuldu ve Patron cihazına bildirim gönderildi.", rec

    def list_approvals(self, *, status: Optional[str] = None, user_id: Optional[int] = None) -> List[Dict[str, Any]]:
        uid = self.cloud_db._resolve_user_id(user_id)
        q = "SELECT * FROM approval_requests WHERE (user_id = ? OR user_id IS NULL)"
        params: List[Any] = [uid]
        if status and status != "all":
            q += " AND status = ?"
            params.append(status)
        q += " ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, id DESC LIMIT 100"
        with self.cloud_db.db.get_connection() as conn:
            rows = conn.execute(q, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.get("payload_json") or "{}")
            except Exception:
                d["payload"] = {}
            out.append(d)
        return out

    def decide_approval(
        self,
        approval_id: int,
        *,
        decision: str,  # approved | rejected
        note: str = "",
        actor: Optional[Dict[str, Any]] = None,
        device_id: Optional[str] = None,
        user_id: Optional[int] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        dec = str(decision or "").strip().lower()
        if dec not in ("approved", "rejected"):
            return False, "Karar 'approved' veya 'rejected' olmalıdır!", None
        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        act = actor or {"name": "Patron", "role": ROLE_PATRON}
        decider = str(act.get("name") or "Patron")
        decider_role = normalize_role(act.get("role"))

        with self.cloud_db.db.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM approval_requests WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                (int(approval_id), uid),
            ).fetchone()
            if not row:
                return False, "Onay talebi bulunamadı!", None
            if row["status"] != "pending":
                return False, f"Bu talep daha önce '{row['status']}' olarak sonuçlandırılmış!", None

            conn.execute(
                """
                UPDATE approval_requests
                SET status = ?, decided_by = ?, decided_by_role = ?, decided_at = ?, decision_note = ?
                WHERE id = ?
                """,
                (dec, decider, decider_role, now, str(note or "").strip() or None, int(approval_id)),
            )
            updated = dict(conn.execute("SELECT * FROM approval_requests WHERE id = ?", (int(approval_id),)).fetchone())
            log_audit(
                action=f"APPROVAL_{dec.upper()}",
                entity_type="approval_request",
                entity_id=updated["request_uuid"],
                old_value={"status": "pending", "action_type": updated["action_type"], "related_entity": updated["entity_id"]},
                new_value={"status": dec, "decided_by": decider, "decision_note": note},
                reason=note or f"Yönetici onayı: {dec}",
                actor=act,
                user_id=uid,
                device_id=device_id,
                conn=conn,
            )

        self.cloud_db._sync_doc_to_cloud("approval_requests", f"u{uid}_apr{int(approval_id)}", updated)
        lbl = "onaylandı" if dec == "approved" else "reddedildi"
        return True, f"Talep #{approval_id} yönetici tarafından {lbl}.", updated

    # ════════════════════════════════════════════════════════════════════
    # BÖLÜM 11 — KÖR STOK SAYIMI & KAPALI ÇUVAL -> AÇIK MAMA (KG) DÖNÜŞÜMÜ
    # ════════════════════════════════════════════════════════════════════
    def get_blind_count_products(
        self,
        *,
        mode: str = "full",  # full | category | random
        category_id: Optional[int] = None,
        sample_size: int = 15,
        actor_role: str = ROLE_CALISAN,
        user_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Kör stok sayımı için ürün listesi döndürür.
        KRİTİK: Çalışan (calisan) rolü için sistemdeki mevcut stock_quantity ASLA gönderilmez!
        """
        uid = self.cloud_db._resolve_user_id(user_id)
        is_staff = normalize_role(actor_role) == ROLE_CALISAN
        q = """
            SELECT p.id, p.name, p.barcode, p.category_id, c.name AS category_name,
                   p.unit, p.sale_price, p.stock_quantity, p.shelf_zone
            FROM products p
            LEFT JOIN categories c ON c.id = p.category_id
            WHERE (p.user_id = ? OR p.user_id IS NULL) AND p.is_active = 1
        """
        params: List[Any] = [uid]
        if mode == "category" and category_id:
            q += " AND p.category_id = ?"
            params.append(int(category_id))
        if mode == "random":
            limit = max(3, min(int(sample_size or 15), 100))
            q += f" ORDER BY RANDOM() LIMIT {limit}"
        else:
            q += " ORDER BY p.name ASC"

        with self.cloud_db.db.get_connection() as conn:
            rows = conn.execute(q, params).fetchall()

        products: List[Dict[str, Any]] = []
        for r in rows:
            item = {
                "id": r["id"],
                "name": r["name"],
                "barcode": r["barcode"],
                "category_id": r["category_id"],
                "category_name": r["category_name"] or "Genel",
                "unit": r["unit"] or "adet",
                "shelf_zone": r["shelf_zone"] or "",
            }
            if not is_staff:
                item["expected_stock"] = float(r["stock_quantity"] or 0.0)
            products.append(item)
        return products

    def submit_blind_stock_count(
        self,
        *,
        items: List[Dict[str, Any]],
        mode: str = "full",
        category_id: Optional[int] = None,
        notes: str = "",
        idempotency_key: Optional[str] = None,
        actor: Optional[Dict[str, Any]] = None,
        device_id: Optional[str] = None,
        user_id: Optional[int] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Kör stok sayımını değişmez şekilde kaydeder.
        - Sayılmayan ürünler (counted_stock is None veya '') 'not_counted' olarak kalır (ASLA 0 sayılmaz!).
        - Gerçek stok miktarı otomatik olarak üzerine YAZILMAZ; fark varsa Patron onayı / yeniden sayım talebi oluşur.
        """
        if not items or not isinstance(items, list):
            return False, "Sayım listesi boş olamaz!", None

        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        act = actor or {"name": "Çalışan", "role": ROLE_CALISAN}
        counted_by = str(act.get("name") or "Çalışan")
        counted_by_role = normalize_role(act.get("role"))
        idem_key = str(idempotency_key or "").strip() or None
        count_uuid = idem_key or str(uuid.uuid4())

        discrepancy_count = 0
        total_abs_diff_tl = 0.0
        counted_num = 0
        not_counted_num = 0

        with self.cloud_db.db.get_connection() as conn:
            if idem_key:
                dup = conn.execute(
                    "SELECT id, count_uuid FROM blind_stock_counts WHERE idempotency_key = ? LIMIT 1",
                    (idem_key,),
                ).fetchone()
                if dup:
                    return True, "Bu stok sayımı daha önce kaydedilmiş (mükerrer kayıt engellendi).", {
                        "id": dup["id"],
                        "count_uuid": dup["count_uuid"],
                        "deduplicated": True,
                    }

            cur = conn.execute(
                """
                INSERT INTO blind_stock_counts (
                    count_uuid, user_id, mode, category_id, status,
                    counted_by, counted_by_role, device_id, notes, submitted_at, idempotency_key
                ) VALUES (?, ?, ?, ?, 'submitted', ?, ?, ?, ?, ?, ?)
                """,
                (count_uuid, uid, str(mode or "full"), category_id, counted_by, counted_by_role, device_id, str(notes or "").strip() or None, now, idem_key),
            )
            count_id = cur.lastrowid

            for entry in items:
                pid = int(entry.get("product_id") or 0)
                if pid <= 0:
                    continue
                p_row = conn.execute(
                    "SELECT id, name, unit, stock_quantity, purchase_price, sale_price FROM products WHERE id = ?",
                    (pid,),
                ).fetchone()
                if not p_row:
                    continue

                expected = float(p_row["stock_quantity"] or 0.0)
                unit_cost = float(p_row["purchase_price"] or p_row["sale_price"] or 0.0)
                raw_cnt = entry.get("counted_stock")
                if raw_cnt is None or str(raw_cnt).strip() == "":
                    # KRİTİK: Sayılmayan ürün sıfır sayılmaz -> 'not_counted'
                    counted_val = None
                    diff_qty = None
                    diff_tl = 0.0
                    item_status = "not_counted"
                    not_counted_num += 1
                else:
                    counted_val = round(float(raw_cnt), 3)
                    if counted_val < 0:
                        return False, f"'{p_row['name']}' için sayılan stok negatif olamaz!", None
                    counted_num += 1
                    diff_qty = round(counted_val - expected, 3)
                    diff_tl = round(diff_qty * unit_cost, 2)
                    if abs(diff_qty) < 0.001:
                        item_status = "matched"
                    else:
                        item_status = "discrepancy"
                        discrepancy_count += 1
                        total_abs_diff_tl = round(total_abs_diff_tl + abs(diff_tl), 2)

                conn.execute(
                    """
                    INSERT INTO blind_stock_count_items (
                        count_id, product_id, product_name, unit, expected_stock,
                        counted_stock, diff_qty, unit_cost, diff_value_tl, item_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        count_id, pid, p_row["name"], p_row["unit"] or "adet",
                        expected, counted_val, diff_qty, unit_cost, diff_tl, item_status,
                    ),
                )

            log_audit(
                action="BLIND_STOCK_COUNT_SUBMIT",
                entity_type="blind_stock_count",
                entity_id=count_id,
                new_value={
                    "count_uuid": count_uuid,
                    "mode": mode,
                    "counted_items": counted_num,
                    "not_counted_items": not_counted_num,
                    "discrepancy_count": discrepancy_count,
                    "total_abs_diff_tl": total_abs_diff_tl,
                },
                reason=notes or "Kör stok sayımı gönderildi",
                actor=act,
                user_id=uid,
                device_id=device_id,
                conn=conn,
            )

        if discrepancy_count > 0:
            self.dispatch_event_notification(
                event_type="stock_discrepancy",
                title=f"📦 Stok Sayım Farkı: {discrepancy_count} üründe fark (~{total_abs_diff_tl:,.2f} ₺)",
                body=f"Sayımı yapan: {counted_by} | Sayılan: {counted_num} ürün, Sayılmayan: {not_counted_num}. Gerçek stok değiştirilmedi; Patron onayı bekleniyor.",
                url=f"/?open=stock-counts&id={count_id}",
                tag=f"stock-count-{count_id}",
                event_uuid=f"stock-diff-{count_uuid}",
                metadata={"count_id": count_id, "discrepancy_count": discrepancy_count, "diff_tl": total_abs_diff_tl},
                device_id=device_id,
                user_id=uid,
                async_send=True,
            )

        # Çalışan yanıtında beklenen stok/fark detayı SIZDIRILMAZ!
        result_payload: Dict[str, Any] = {
            "id": count_id,
            "count_uuid": count_uuid,
            "counted_items": counted_num,
            "not_counted_items": not_counted_num,
            "submitted_at": now,
            "immutable": True,
        }
        if counted_by_role == ROLE_PATRON:
            result_payload["discrepancy_count"] = discrepancy_count
            result_payload["total_abs_diff_tl"] = total_abs_diff_tl

        return True, f"Kör stok sayımı (#{count_id}) kaydedildi ({counted_num} ürün sayıldı, {not_counted_num} sayılmadı). Kayıt kilitlendi.", result_payload

    def list_blind_stock_counts(self, user_id: Optional[int] = None) -> List[Dict[str, Any]]:
        uid = self.cloud_db._resolve_user_id(user_id)
        with self.cloud_db.db.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT c.*,
                       COUNT(i.id) AS total_items,
                       SUM(CASE WHEN i.item_status = 'discrepancy' THEN 1 ELSE 0 END) AS discrepancy_count,
                       SUM(CASE WHEN i.item_status = 'not_counted' THEN 1 ELSE 0 END) AS not_counted_count,
                       COALESCE(SUM(CASE WHEN i.item_status = 'discrepancy' THEN ABS(i.diff_value_tl) ELSE 0 END), 0) AS total_abs_diff_tl
                FROM blind_stock_counts c
                LEFT JOIN blind_stock_count_items i ON i.count_id = c.id
                WHERE (c.user_id = ? OR c.user_id IS NULL)
                GROUP BY c.id
                ORDER BY c.id DESC LIMIT 50
                """,
                (uid,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_blind_stock_count_detail(self, count_id: int, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        uid = self.cloud_db._resolve_user_id(user_id)
        with self.cloud_db.db.get_connection() as conn:
            head = conn.execute(
                "SELECT * FROM blind_stock_counts WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                (int(count_id), uid),
            ).fetchone()
            if not head:
                return None
            items = conn.execute(
                "SELECT * FROM blind_stock_count_items WHERE count_id = ? ORDER BY CASE item_status WHEN 'discrepancy' THEN 0 WHEN 'not_counted' THEN 2 ELSE 1 END, product_name ASC",
                (int(count_id),),
            ).fetchall()
        return {"count": dict(head), "items": [dict(i) for i in items]}

    def resolve_blind_stock_count_item(
        self,
        count_id: int,
        item_id: int,
        *,
        action: str,  # approve_adjust | request_recount
        note: str = "",
        actor: Optional[Dict[str, Any]] = None,
        device_id: Optional[str] = None,
        user_id: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """Patron stok farkını onaylayarak stoğa uygular VEYA bağımsız yeniden sayım ister."""
        act_type = str(action or "").strip().lower()
        if act_type not in ("approve_adjust", "request_recount"):
            return False, "Geçersiz işlem! 'approve_adjust' veya 'request_recount' seçiniz."

        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        act = actor or {"name": "Patron", "role": ROLE_PATRON}
        resolver = str(act.get("name") or "Patron")

        with self.cloud_db.db.get_connection() as conn:
            item = conn.execute(
                "SELECT * FROM blind_stock_count_items WHERE id = ? AND count_id = ?",
                (int(item_id), int(count_id)),
            ).fetchone()
            if not item:
                return False, "Sayım satırı bulunamadı!"
            if item["counted_stock"] is None:
                return False, "Sayılmamış ürün için stok düzeltmesi uygulanamaz!"

            if act_type == "approve_adjust":
                p_row = conn.execute("SELECT stock_quantity FROM products WHERE id = ?", (int(item["product_id"]),)).fetchone()
                old_stock = float(p_row["stock_quantity"]) if p_row else float(item["expected_stock"])
                new_stock = float(item["counted_stock"])
                conn.execute(
                    "UPDATE products SET stock_quantity = ?, updated_at = ?, synced_to_cloud = 0 WHERE id = ?",
                    (new_stock, now, int(item["product_id"])),
                )
                conn.execute(
                    """
                    UPDATE blind_stock_count_items
                    SET item_status = 'approved_adjust', resolved_by = ?, resolved_at = ?, resolution_note = ?
                    WHERE id = ?
                    """,
                    (resolver, now, str(note or "").strip() or "Patron onayıyla stok güncellendi", int(item_id)),
                )
                log_audit(
                    action="STOCK_COUNT_APPROVED_ADJUST",
                    entity_type="product",
                    entity_id=int(item["product_id"]),
                    old_value={"stock_quantity": old_stock, "count_id": int(count_id)},
                    new_value={"stock_quantity": new_stock, "diff_qty": item["diff_qty"], "diff_value_tl": item["diff_value_tl"]},
                    reason=note or f"Kör sayım #{count_id} Patron onaylı stok düzeltmesi",
                    actor=act,
                    user_id=uid,
                    device_id=device_id,
                    conn=conn,
                )
                msg = f"'{item['product_name']}' stoğu Patron onayıyla {old_stock} -> {new_stock} olarak güncellendi."
            else:
                conn.execute(
                    """
                    UPDATE blind_stock_count_items
                    SET item_status = 'recount_requested', resolved_by = ?, resolved_at = ?, resolution_note = ?
                    WHERE id = ?
                    """,
                    (resolver, now, str(note or "").strip() or "Bağımsız yeniden sayım talep edildi", int(item_id)),
                )
                log_audit(
                    action="STOCK_COUNT_RECOUNT_REQUESTED",
                    entity_type="blind_stock_count_item",
                    entity_id=int(item_id),
                    new_value={"product_id": item["product_id"], "product_name": item["product_name"], "count_id": int(count_id)},
                    reason=note or "Bağımsız yeniden sayım talep edildi",
                    actor=act,
                    user_id=uid,
                    device_id=device_id,
                    conn=conn,
                )
                msg = f"'{item['product_name']}' için bağımsız yeniden sayım talep edildi (gerçek stok değiştirilmedi)."

            # Tüm discrepancy satırları çözüldüyse başlığı reviewed/resolved yap
            rem = conn.execute(
                "SELECT COUNT(*) AS cnt FROM blind_stock_count_items WHERE count_id = ? AND item_status = 'discrepancy'",
                (int(count_id),),
            ).fetchone()
            new_head_status = "resolved" if (rem and int(rem["cnt"]) == 0) else "reviewed"
            conn.execute(
                "UPDATE blind_stock_counts SET status = ?, reviewed_by = ?, reviewed_at = ? WHERE id = ?",
                (new_head_status, resolver, now, int(count_id)),
            )

        return True, msg

    def convert_closed_bag_to_open_kg(
        self,
        *,
        closed_product_id: int,
        open_product_id: int,
        bags_opened: float,
        kg_per_bag: float,
        note: str = "",
        actor: Optional[Dict[str, Any]] = None,
        device_id: Optional[str] = None,
        user_id: Optional[int] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Kapalı mama çuvalı açıldığında kapalı stoktan (adet) düşüp açık mama stoğuna (kg) ekler."""
        if int(closed_product_id) == int(open_product_id):
            return False, "Kapalı çuval ürünü ile açık mama ürünü farklı olmalıdır!", None
        bags = round(float(bags_opened or 0), 3)
        kg_each = round(float(kg_per_bag or 0), 3)
        if bags <= 0 or kg_each <= 0:
            return False, "Açılan çuval adedi ve çuval ağırlığı (kg) 0'dan büyük olmalıdır!", None

        total_kg = round(bags * kg_each, 3)
        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        conv_uuid = str(uuid.uuid4())
        act = actor or {"name": "Patron", "role": ROLE_PATRON}
        actor_name = str(act.get("name") or "Patron")
        actor_role = normalize_role(act.get("role"))

        with self.cloud_db.db.get_connection() as conn:
            closed_p = conn.execute("SELECT * FROM products WHERE id = ? AND is_active = 1", (int(closed_product_id),)).fetchone()
            open_p = conn.execute("SELECT * FROM products WHERE id = ? AND is_active = 1", (int(open_product_id),)).fetchone()
            if not closed_p or not open_p:
                return False, "Kapalı veya açık mama ürünü bulunamadı!", None

            old_closed_qty = float(closed_p["stock_quantity"] or 0.0)
            old_open_qty = float(open_p["stock_quantity"] or 0.0)
            if old_closed_qty < bags:
                return False, f"Yetersiz kapalı çuval stoğu! Mevcut: {old_closed_qty}, açılmak istenen: {bags}", None

            new_closed_qty = round(old_closed_qty - bags, 3)
            new_open_qty = round(old_open_qty + total_kg, 3)

            conn.execute(
                "UPDATE products SET stock_quantity = ?, updated_at = ?, synced_to_cloud = 0 WHERE id = ?",
                (new_closed_qty, now, int(closed_product_id)),
            )
            conn.execute(
                "UPDATE products SET stock_quantity = ?, updated_at = ?, synced_to_cloud = 0 WHERE id = ?",
                (new_open_qty, now, int(open_product_id)),
            )
            cur = conn.execute(
                """
                INSERT INTO bag_conversions (
                    conversion_uuid, user_id, closed_product_id, open_product_id,
                    bags_opened, kg_per_bag, total_kg_added, actor_name, actor_role,
                    device_id, note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (conv_uuid, uid, int(closed_product_id), int(open_product_id), bags, kg_each, total_kg, actor_name, actor_role, device_id, str(note or "").strip() or None, now),
            )
            conv_id = cur.lastrowid
            log_audit(
                action="BAG_TO_OPEN_KG_CONVERSION",
                entity_type="bag_conversion",
                entity_id=conv_id,
                old_value={"closed_product": closed_p["name"], "closed_stock": old_closed_qty, "open_product": open_p["name"], "open_stock": old_open_qty},
                new_value={"bags_opened": bags, "kg_per_bag": kg_each, "total_kg_added": total_kg, "new_closed_stock": new_closed_qty, "new_open_stock": new_open_qty},
                reason=note or "Kapalı çuval açılarak açık mama stoğuna aktarıldı",
                actor=act,
                user_id=uid,
                device_id=device_id,
                conn=conn,
            )

        return True, f"{bags:g} adet '{closed_p['name']}' açılarak +{total_kg:g} kg '{open_p['name']}' stoğuna eklendi.", {
            "id": conv_id,
            "conversion_uuid": conv_uuid,
            "closed_product_name": closed_p["name"],
            "new_closed_stock": new_closed_qty,
            "open_product_name": open_p["name"],
            "new_open_stock": new_open_qty,
            "total_kg_added": total_kg,
        }

    # ════════════════════════════════════════════════════════════════════
    # BÖLÜM 16 — MASAÜSTÜ HEARTBEAT VE DURUM İZLEME
    # ════════════════════════════════════════════════════════════════════
    def record_desktop_heartbeat(
        self,
        *,
        device_id: str,
        hostname: str = "",
        app_version: str = "1.0.0",
        last_sync_at: Optional[str] = None,
        pending_queue_count: int = 0,
        failed_queue_count: int = 0,
        hardware_status: Optional[Dict[str, Any]] = None,
        ip_address: Optional[str] = None,
        user_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        dev = str(device_id or "gm-desktop").strip()[:80]
        rec = {
            "device_id": dev,
            "user_id": uid,
            "hostname": str(hostname or "")[:80],
            "app_version": str(app_version or "1.0.0")[:30],
            "last_seen_at": now,
            "last_sync_at": last_sync_at or now,
            "pending_queue_count": int(pending_queue_count or 0),
            "failed_queue_count": int(failed_queue_count or 0),
            "hardware_status_json": json.dumps(hardware_status or {}, ensure_ascii=False),
            "ip_address": ip_address,
        }
        with self.cloud_db.db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO desktop_heartbeats (
                    device_id, user_id, hostname, app_version, last_seen_at,
                    last_sync_at, pending_queue_count, failed_queue_count, hardware_status_json, ip_address
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    hostname = excluded.hostname,
                    app_version = excluded.app_version,
                    last_seen_at = excluded.last_seen_at,
                    last_sync_at = excluded.last_sync_at,
                    pending_queue_count = excluded.pending_queue_count,
                    failed_queue_count = excluded.failed_queue_count,
                    hardware_status_json = excluded.hardware_status_json,
                    ip_address = excluded.ip_address
                """,
                (
                    rec["device_id"], uid, rec["hostname"], rec["app_version"], rec["last_seen_at"],
                    rec["last_sync_at"], rec["pending_queue_count"], rec["failed_queue_count"],
                    rec["hardware_status_json"], rec["ip_address"],
                ),
            )
        self.cloud_db._sync_doc_to_cloud("desktop_heartbeats", f"u{uid}_{dev}", rec)
        return rec

    def get_desktop_status(self, user_id: Optional[int] = None, stale_threshold_sec: int = 420) -> Dict[str, Any]:
        uid = self.cloud_db._resolve_user_id(user_id)
        now_dt = get_turkey_now()
        with self.cloud_db.db.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM desktop_heartbeats WHERE (user_id = ? OR user_id IS NULL) ORDER BY last_seen_at DESC",
                (uid,),
            ).fetchall()

        devices: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            age_sec = None
            try:
                seen_dt = datetime.strptime(str(d["last_seen_at"])[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TURKEY_TZ)
                age_sec = max(0, int((now_dt - seen_dt).total_seconds()))
            except Exception:
                age_sec = None
            is_online = age_sec is not None and age_sec <= stale_threshold_sec
            try:
                hw = json.loads(d.get("hardware_status_json") or "{}")
            except Exception:
                hw = {}
            devices.append({
                "device_id": d["device_id"],
                "hostname": d["hostname"] or "Mağaza POS PC",
                "app_version": d["app_version"] or "1.0.0",
                "last_seen_at": d["last_seen_at"],
                "last_sync_at": d["last_sync_at"],
                "seconds_since_last_seen": age_sec,
                "connection_state": "online" if is_online else "unverified_offline",
                "status_label": (
                    "Bağlı"
                    if is_online
                    else "Bağlantısı doğrulanamıyor / Çevrimdışı (PC kapalı, uygulama kapalı veya internet kesik olabilir)"
                ),
                "pending_queue_count": int(d.get("pending_queue_count") or 0),
                "failed_queue_count": int(d.get("failed_queue_count") or 0),
                "hardware_status": hw,
            })
        return {
            "devices": devices,
            "primary_device": devices[0] if devices else None,
            "stale_threshold_sec": stale_threshold_sec,
        }

    # ════════════════════════════════════════════════════════════════════
    # BÖLÜM 12 & 13 — GELECEK DONANIM VE YAPAY ZEKÂ OLAY ŞEMASI
    # ════════════════════════════════════════════════════════════════════
    def record_hardware_event(self, data: Dict[str, Any], user_id: Optional[int] = None) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        ev_uuid = str(data.get("event_uuid") or "").strip() or str(uuid.uuid4())
        hw_type = str(data.get("hardware_type") or "").strip()
        ev_type = str(data.get("event_type") or "").strip()
        if not hw_type or not ev_type:
            return False, "hardware_type ve event_type zorunludur!", None

        with self.cloud_db.db.get_connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO hardware_events (
                    event_uuid, user_id, device_id, hardware_type, event_type, severity,
                    sensor_verified, authorized, open_duration_ms, linked_sale_id,
                    camera_clip_ref, payload_json, device_timestamp, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev_uuid, uid, data.get("device_id"), hw_type, ev_type,
                    str(data.get("severity") or "info"),
                    1 if data.get("sensor_verified") else 0,
                    1 if data.get("authorized") else 0,
                    data.get("open_duration_ms"),
                    data.get("linked_sale_id"),
                    data.get("camera_clip_ref"),
                    json.dumps(data.get("payload") or {}, ensure_ascii=False),
                    data.get("device_timestamp") or now,
                    now,
                ),
            )
        if ev_type in ("drawer_opened_unauthorized", "drawer_disconnected", "camera_disconnected"):
            self.dispatch_event_notification(
                event_type="hardware_disconnected",
                title=f"🔌 Donanım Olayı: {hw_type} ({ev_type})",
                body=f"Cihaz: {data.get('device_id') or 'POS'} | Sensör doğrulamalı: {'Evet' if data.get('sensor_verified') else 'Hayır'}",
                url="/?open=hardware-events",
                tag=f"hw-{hw_type}-{ev_type}",
                event_uuid=f"hw-push-{ev_uuid}",
                coalesce_key=f"hw:{hw_type}:{ev_type}:{data.get('device_id') or 'pos'}",
                coalesce_window_sec=300,
                is_test_event=bool(data.get("is_test")),
                user_id=uid,
                async_send=True,
            )
        return True, "Donanım olayı kaydedildi.", {"event_uuid": ev_uuid}

    def record_ai_product_movement(self, data: Dict[str, Any], user_id: Optional[int] = None) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Yerel AI ürün hareketi olayını şemaya uygun kaydeder.
        - Sıradan insan hareketlerini reddeder/görmezden gelir.
        - Stoktan OTOMATİK DÜŞMEZ ve personele OTOMATİK SUÇLAMA yapmaz!
        - Video ikili verisini Firestore/DB içine yüklemez, yalnızca yerel klip referansını saklar.
        """
        m_type = str(data.get("movement_type") or "").strip().lower()
        if m_type in IGNORED_AI_HUMAN_ACTIVITIES:
            return True, "Normal insan hareketi ürün hareketi olarak kaydedilmez.", {"ignored": True}
        if m_type not in ALLOWED_AI_MOVEMENTS:
            return False, f"Geçersiz hareket türü: {m_type}", None

        uid = self.cloud_db._resolve_user_id(user_id)
        now = get_turkey_now_str()
        ev_uuid = str(data.get("event_uuid") or "").strip() or str(uuid.uuid4())
        conf = max(0.0, min(1.0, float(data.get("confidence_score") or 0.0)))
        review_status = "needs_review_low_confidence" if conf < 0.70 else "pending_review"
        match_status = str(data.get("sale_match_status") or "unmatched")

        with self.cloud_db.db.get_connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO ai_product_movement_events (
                    event_uuid, user_id, occurred_at, camera_id, shelf_zone_id,
                    movement_type, product_class, confidence_score,
                    pre_event_video_ref, post_event_video_ref,
                    linked_sale_id, sale_match_status, admin_review_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev_uuid, uid, str(data.get("occurred_at") or now),
                    str(data.get("camera_id") or "tapo-c200"),
                    str(data.get("shelf_zone_id") or "roi-default"),
                    m_type, data.get("product_class"), conf,
                    data.get("pre_event_video_ref"), data.get("post_event_video_ref"),
                    data.get("linked_sale_id"), match_status, review_status, now,
                ),
            )

        if match_status == "unmatched":
            self.dispatch_event_notification(
                event_type="unmatched_product_movement",
                title="📹 İnceleme Gerektiren Ürün Hareketi Algılandı",
                body=f"Bölge: {data.get('shelf_zone_id') or '-'} | Tür: {m_type} | Güven: %{int(conf * 100)} (Kesin hüküm değildir, yönetici incelemesi gerekir).",
                url="/?open=hardware-events",
                tag=f"ai-move-{ev_uuid[:8]}",
                event_uuid=f"ai-push-{ev_uuid}",
                is_test_event=bool(data.get("is_test")),
                user_id=uid,
                async_send=True,
            )
        return True, "Ürün hareketi olayı inceleme kuyruğuna kaydedildi.", {"event_uuid": ev_uuid, "admin_review_status": review_status}

    def list_hardware_and_ai_events(self, user_id: Optional[int] = None, limit: int = 40) -> Dict[str, Any]:
        uid = self.cloud_db._resolve_user_id(user_id)
        safe_limit = max(1, min(int(limit or 40), 200))
        with self.cloud_db.db.get_connection() as conn:
            hw = conn.execute(
                "SELECT * FROM hardware_events WHERE (user_id = ? OR user_id IS NULL) ORDER BY id DESC LIMIT ?",
                (uid, safe_limit),
            ).fetchall()
            ai = conn.execute(
                "SELECT * FROM ai_product_movement_events WHERE (user_id = ? OR user_id IS NULL) ORDER BY id DESC LIMIT ?",
                (uid, safe_limit),
            ).fetchall()
        return {
            "hardware_events": [dict(r) for r in hw],
            "ai_product_movements": [dict(r) for r in ai],
        }

    def export_audit_logs_csv(self, **filters) -> str:
        logs = get_audit_logs(db=self.cloud_db.db, **filters)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["ID", "Olay UUID", "Sunucu Zamanı", "Cihaz Zamanı", "Cihaz ID", "Kullanıcı", "Rol", "İşlem", "Varlık", "Varlık ID", "Neden", "Önceki Değer", "Yeni Değer"])
        for l in logs:
            writer.writerow([
                l.get("id"), l.get("event_uuid") or "", l.get("server_timestamp") or l.get("created_at"),
                l.get("device_timestamp") or l.get("created_at"), l.get("device_id") or "",
                l.get("actor_name"), l.get("actor_role"), l.get("action"),
                l.get("entity_type"), l.get("entity_id") or "", l.get("reason") or "",
                json.dumps(l.get("old_value"), ensure_ascii=False) if l.get("old_value") is not None else "",
                json.dumps(l.get("new_value"), ensure_ascii=False) if l.get("new_value") is not None else "",
            ])
        return buf.getvalue()
