"""Web Push (VAPID) notification service with strict test/dev/prod isolation,
cross-restart Firestore atomic event_id deduplication, and repeated-event coalescing.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import NonCallableMock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.config import (
    DATA_DIR,
    get_app_env,
    get_turkey_now_str,
    is_real_push_allowed,
    is_test_environment,
)

logger = logging.getLogger(__name__)

_VAPID_FILE = DATA_DIR / "vapid_keys.json"
_SUBS_FILE = DATA_DIR / "push_subscriptions.json"
_SENT_EVENTS_FILE = DATA_DIR / "sent_push_events.json"

_VAPID_LOCK = threading.Lock()
_SUBS_LOCK = threading.Lock()
_DEDUP_LOCK = threading.Lock()

_VAPID_CLAIMS_SUB = os.getenv("VAPID_CLAIMS_EMAIL", "mailto:bildirim@gallusmama.com")

# In-memory deduplication & coalescing caches (protected by _DEDUP_LOCK)
_SENT_EVENT_IDS: Dict[str, float] = {}
_COALESCE_TIMESTAMPS: Dict[str, float] = {}
_MOCK_PUSH_LOG: List[Dict[str, Any]] = []
_MAX_INMEM_EVENTS = 4000
_EVENT_TTL_SEC = 7 * 24 * 3600  # 7 days


def get_mock_push_log() -> List[Dict[str, Any]]:
    """Test/development ortamında yakalanan sahte (mock) bildirim kayıtlarını döndürür."""
    with _DEDUP_LOCK:
        return list(_MOCK_PUSH_LOG)


def clear_mock_push_log() -> None:
    """Testler arasında mock bildirim ve bellek içi dedup önbelleğini sıfırlar."""
    with _DEDUP_LOCK:
        _MOCK_PUSH_LOG.clear()
        _SENT_EVENT_IDS.clear()
        _COALESCE_TIMESTAMPS.clear()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sub_doc_id(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:32]


def _event_doc_id(event_id: str) -> str:
    return hashlib.sha256(str(event_id).encode("utf-8")).hexdigest()[:40]


def _generate_vapid_keypair() -> Dict[str, str]:
    """Generates a new EC P-256 VAPID keypair (PEM private key + base64url uncompressed public key)."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    public_numbers = private_key.public_key().public_numbers()
    x_bytes = public_numbers.x.to_bytes(32, "big")
    y_bytes = public_numbers.y.to_bytes(32, "big")
    public_raw = b"\x04" + x_bytes + y_bytes
    public_b64 = _b64url_encode(public_raw)
    return {"public_key": public_b64, "private_key": private_pem}


def _get_cloud_db():
    if is_test_environment():
        return None
    try:
        from app.database.cloud_db import CloudDatabase

        cdb = CloudDatabase()
        cdb.ensure_firebase()
        return cdb
    except Exception:
        return None


def _load_local_sent_events() -> Dict[str, float]:
    if is_test_environment() or not _SENT_EVENTS_FILE.exists():
        return {}
    try:
        raw = json.loads(_SENT_EVENTS_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            now = time.time()
            return {str(k): float(v) for k, v in raw.items() if now - float(v) < _EVENT_TTL_SEC}
    except Exception:
        pass
    return {}


def _save_local_sent_events(events: Dict[str, float]) -> None:
    if is_test_environment():
        return
    try:
        now = time.time()
        pruned = {k: v for k, v in events.items() if now - v < _EVENT_TTL_SEC}
        if len(pruned) > _MAX_INMEM_EVENTS:
            sorted_items = sorted(pruned.items(), key=lambda kv: kv[1], reverse=True)[:_MAX_INMEM_EVENTS]
            pruned = dict(sorted_items)
        _SENT_EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _SENT_EVENTS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(pruned), encoding="utf-8")
        tmp.replace(_SENT_EVENTS_FILE)
    except Exception as exc:
        logger.debug("Sent push events local write warning: %s", exc)


def _claim_event_id(event_id: str, title: str, tag: str) -> bool:
    """Atomik olarak event_id için gönderim hakkı alır (aynı olayın tekrarını
    worker'lar, thread'ler, Electron/Render restart'ları boyunca engeller).
    True => İlk kez görülüyor, gönderilebilir.
    False => Daha önce gönderilmiş (duplicate).
    """
    ev_key = str(event_id or "").strip()
    if not ev_key:
        return True

    now = time.time()
    with _DEDUP_LOCK:
        if not _SENT_EVENT_IDS and not is_test_environment():
            _SENT_EVENT_IDS.update(_load_local_sent_events())

        # Bellek içi hızlı tekrar kontrolü
        if ev_key in _SENT_EVENT_IDS and (now - _SENT_EVENT_IDS[ev_key] < _EVENT_TTL_SEC):
            return False

        # Bulut (Firestore) atomik create() kontrolü — Render restart & çoklu worker koruması!
        cdb = _get_cloud_db()
        if cdb and cdb.firestore_db:
            doc_id = _event_doc_id(ev_key)
            doc_ref = cdb.firestore_db.collection("sent_notification_events").document(doc_id)
            try:
                doc_ref.create({
                    "event_id": ev_key[:200],
                    "title": str(title or "")[:140],
                    "tag": str(tag or "")[:60],
                    "created_ts": now,
                    "created_at": get_turkey_now_str(),
                })
            except Exception as exc:
                err_name = type(exc).__name__.lower()
                err_msg = str(exc).lower()
                if "alreadyexists" in err_name or "already exists" in err_msg or "409" in err_msg:
                    _SENT_EVENT_IDS[ev_key] = now
                    return False
                logger.debug("Firestore event dedup warning (fallback local): %s", exc)

        _SENT_EVENT_IDS[ev_key] = now
        if len(_SENT_EVENT_IDS) > _MAX_INMEM_EVENTS:
            oldest = sorted(_SENT_EVENT_IDS.items(), key=lambda kv: kv[1])[:500]
            for k, _ in oldest:
                _SENT_EVENT_IDS.pop(k, None)
        _save_local_sent_events(_SENT_EVENT_IDS)
        return True


def _check_and_mark_coalesce(coalesce_key: Optional[str], window_sec: int) -> bool:
    """Tekrarlanan olayları (ör. kamera kopması, senkronizasyon hatası) belirli bir
    pencere içinde birleştirir. True => Gönderilebilir, False => Pencere içinde bastırıldı.
    """
    ck = str(coalesce_key or "").strip()
    if not ck or window_sec <= 0:
        return True

    now = time.time()
    with _DEDUP_LOCK:
        last_ts = _COALESCE_TIMESTAMPS.get(ck)
        if last_ts is not None and (now - last_ts) < window_sec:
            return False

        # Çoklu worker / Render restart için Firestore son gönderim zamanını da kontrol et
        cdb = _get_cloud_db()
        if cdb and cdb.firestore_db:
            doc_id = _event_doc_id(f"coalesce:{ck}")
            doc_ref = cdb.firestore_db.collection("notification_coalesce").document(doc_id)
            try:
                snap = doc_ref.get()
                if snap.exists:
                    d = snap.to_dict() or {}
                    remote_ts = float(d.get("last_sent_ts") or 0.0)
                    if (now - remote_ts) < window_sec:
                        _COALESCE_TIMESTAMPS[ck] = remote_ts
                        return False
                doc_ref.set({
                    "coalesce_key": ck[:180],
                    "last_sent_ts": now,
                    "updated_at": get_turkey_now_str(),
                })
            except Exception as exc:
                logger.debug("Coalesce Firestore warning: %s", exc)

        _COALESCE_TIMESTAMPS[ck] = now
        return True


def get_vapid_keys() -> Dict[str, str]:
    """Returns persistent VAPID keys from env, Firestore, or local disk (auto-generating if missing)."""
    env_pub = os.getenv("VAPID_PUBLIC_KEY", "").strip()
    env_priv = os.getenv("VAPID_PRIVATE_KEY", "").strip()
    if env_pub and env_priv:
        return {"public_key": env_pub, "private_key": env_priv}

    with _VAPID_LOCK:
        if _VAPID_FILE.exists():
            try:
                data = json.loads(_VAPID_FILE.read_text(encoding="utf-8"))
                if data.get("public_key") and data.get("private_key"):
                    return data
            except Exception as exc:
                logger.warning("VAPID local read error: %s", exc)

        cdb = _get_cloud_db()
        firestore_read_failed = False
        if cdb and cdb.firestore_db:
            try:
                doc = cdb.firestore_db.collection("system_settings").document("web_push_vapid").get()
                if doc.exists:
                    data = doc.to_dict() or {}
                    if data.get("public_key") and data.get("private_key"):
                        _save_vapid_local(data)
                        return {"public_key": data["public_key"], "private_key": data["private_key"]}
            except Exception as exc:
                firestore_read_failed = True
                logger.warning("VAPID Firestore read error (mevcut anahtar korunacak, üzerine yazılmayacak): %s", exc)

        # KRİTİK GÜVENLİK: Firestore geçici olarak okunamadıysa (örn. 429 kota/ağ hatası)
        # yeni VAPID anahtarı üretip Firestore'daki gerçek iPhone anahtarının üzerine ASLA YAZMA!
        if firestore_read_failed:
            raise RuntimeError("VAPID anahtarı geçici olarak Firestore'dan okunamadı; mevcut cihaz aboneliklerini korumak için yeni anahtar üretilmedi.")

        keys = _generate_vapid_keypair()
        _save_vapid_local(keys)
        if cdb and cdb.firestore_db:
            try:
                cdb.firestore_db.collection("system_settings").document("web_push_vapid").set({
                    "public_key": keys["public_key"],
                    "private_key": keys["private_key"],
                    "updated_at": get_turkey_now_str(),
                })
            except Exception as exc:
                logger.warning("VAPID Firestore write error: %s", exc)
        return keys


def _save_vapid_local(keys: Dict[str, str]) -> None:
    try:
        _VAPID_FILE.parent.mkdir(parents=True, exist_ok=True)
        _VAPID_FILE.write_text(json.dumps(keys, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("VAPID local write error: %s", exc)


def _load_local_subs() -> Dict[str, Dict[str, Any]]:
    if not _SUBS_FILE.exists():
        return {}
    try:
        data = json.loads(_SUBS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_local_subs(subs: Dict[str, Dict[str, Any]]) -> None:
    try:
        _SUBS_FILE.parent.mkdir(parents=True, exist_ok=True)
        _SUBS_FILE.write_text(json.dumps(subs, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Push subscriptions local write error: %s", exc)


def save_subscription(subscription: Dict[str, Any], user_id: int = 1, device_label: str = "") -> tuple[bool, str]:
    """Saves or updates a Web Push subscription in local disk and Firestore."""
    endpoint = (subscription or {}).get("endpoint", "").strip()
    keys = (subscription or {}).get("keys") or {}
    if not endpoint or not keys.get("p256dh") or not keys.get("auth"):
        return False, "Geçersiz bildirim aboneliği verisi."

    doc_id = _sub_doc_id(endpoint)
    record = {
        "id": doc_id,
        "user_id": int(user_id),
        "endpoint": endpoint,
        "keys": {
            "p256dh": str(keys["p256dh"]),
            "auth": str(keys["auth"]),
        },
        "device_label": device_label[:120] if device_label else "",
        "updated_at": get_turkey_now_str(),
    }

    with _SUBS_LOCK:
        subs = _load_local_subs()
        subs[doc_id] = record
        _save_local_subs(subs)

    cdb = _get_cloud_db()
    if cdb and cdb.firestore_db:
        try:
            cdb.firestore_db.collection("push_subscriptions").document(doc_id).set(record)
        except Exception as exc:
            logger.warning("Push subscription Firestore save error: %s", exc)

    return True, "Bildirim aboneliği kaydedildi."


def remove_subscription(endpoint: str) -> bool:
    """Removes a Web Push subscription by endpoint."""
    endpoint = (endpoint or "").strip()
    if not endpoint:
        return False
    doc_id = _sub_doc_id(endpoint)

    with _SUBS_LOCK:
        subs = _load_local_subs()
        subs.pop(doc_id, None)
        _save_local_subs(subs)

    cdb = _get_cloud_db()
    if cdb and cdb.firestore_db:
        try:
            cdb.firestore_db.collection("push_subscriptions").document(doc_id).delete()
        except Exception as exc:
            logger.warning("Push subscription Firestore delete error: %s", exc)
    return True


def preload_subscriptions_and_vapid() -> int:
    """Açılışta VAPID anahtarını ve kayıtlı push cihazlarını yerel diske önbellekler.
    Böylece ilk satıştan itibaren bildirimler Firestore geçici dalgalanmalarından etkilenmez."""
    try:
        get_vapid_keys()
    except Exception as exc:
        logger.debug("VAPID preload uyarısı: %s", exc)
    try:
        subs = list_subscriptions(user_id=None)
        return len(subs)
    except Exception as exc:
        logger.debug("Push abonelik preload uyarısı: %s", exc)
        return 0


def get_push_status_info(user_id: Optional[int] = None) -> Dict[str, Any]:
    """Bildirim sisteminin salt-okunur tanı bilgilerini döner (gizli anahtar içermez, bildirim göndermez)."""
    from urllib.parse import urlparse as _urlparse

    subs = list_subscriptions(user_id=user_id)
    if not subs and user_id is not None:
        subs = list_subscriptions(user_id=None)
    hosts = sorted({_urlparse(str(s.get("endpoint") or "")).netloc for s in subs if s.get("endpoint")})
    vapid_ok = False
    vapid_prefix = ""
    try:
        v = get_vapid_keys()
        pub = str(v.get("public_key") or "")
        vapid_ok = bool(pub and v.get("private_key"))
        vapid_prefix = pub[:16]
    except Exception:
        pass
    return {
        "ok": True,
        "subscription_count": len(subs),
        "hosts": hosts,
        "has_local_subs_cache": _SUBS_FILE.exists(),
        "has_local_vapid_cache": _VAPID_FILE.exists(),
        "vapid_ready": vapid_ok,
        "vapid_public_prefix": vapid_prefix,
        "real_push_allowed": is_real_push_allowed(),
        "env": get_app_env(),
    }


def list_subscriptions(user_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Lists active push subscriptions from Firestore (merged with local cache)."""
    merged: Dict[str, Dict[str, Any]] = {}
    with _SUBS_LOCK:
        merged.update(_load_local_subs())

    cdb = _get_cloud_db()
    if cdb and cdb.firestore_db:
        try:
            docs = cdb.firestore_db.collection("push_subscriptions").stream()
            for doc in docs:
                d = doc.to_dict() or {}
                if d.get("endpoint") and d.get("keys"):
                    merged[doc.id] = d
            if merged:
                with _SUBS_LOCK:
                    _save_local_subs(merged)
        except Exception as exc:
            logger.warning("Push subscription Firestore list error: %s", exc)

    result = list(merged.values())
    if user_id is not None:
        result = [s for s in result if int(s.get("user_id", 1)) == int(user_id)]
    return result


def send_push_to_all(
    title: str,
    body: str,
    url: str = "/",
    tag: str = "pos-sale",
    user_id: Optional[int] = None,
    *,
    event_id: Optional[str] = None,
    coalesce_key: Optional[str] = None,
    coalesce_window_sec: int = 0,
    is_test_event: bool = False,
) -> Dict[str, Any]:
    """Sends a Web Push notification to all subscribed devices with strict test-env blocking,
    cross-restart atomic event_id deduplication, and repeated-event coalescing."""
    resolved_event_id = str(event_id or "").strip() or str(uuid.uuid4())

    # 1. Tekrarlanan olay birleştirme (örn. kamera / donanım kopmaları)
    if coalesce_key and coalesce_window_sec > 0:
        if not _check_and_mark_coalesce(coalesce_key, coalesce_window_sec):
            return {
                "sent": 0,
                "failed": 0,
                "removed": 0,
                "total_subs": 0,
                "coalesced": True,
                "coalesce_key": coalesce_key,
                "event_id": resolved_event_id,
                "last_error": "",
            }

    # 2. Benzersiz event_id mükerrer kontrolü (aynı olay 2. kez gönderilemez!)
    if not _claim_event_id(resolved_event_id, title=title, tag=tag):
        return {
            "sent": 0,
            "failed": 0,
            "removed": 0,
            "total_subs": 0,
            "deduplicated": True,
            "event_id": resolved_event_id,
            "last_error": "",
        }

    try:
        from py_vapid import Vapid
        from pywebpush import WebPushException, webpush
    except ImportError:
        logger.warning("pywebpush yüklü değil; telefon bildirimi gönderilemedi.")
        return {"sent": 0, "failed": 0, "removed": 0, "total_subs": 0, "event_id": resolved_event_id, "last_error": "pywebpush yüklü değil"}

    # 3. ORTAM İZOLASYONU: Test veya development ortamında (veya is_test_event=True iken)
    # pywebpush.webpush açıkça mocklanmamışsa GERÇEK CİHAZLARA ASLA BİLDİRİM GÖNDERME!
    webpush_is_mocked = isinstance(webpush, NonCallableMock)
    if (not is_real_push_allowed() or is_test_event) and not webpush_is_mocked:
        env_name = get_app_env()
        mock_record = {
            "event_id": resolved_event_id,
            "title": title,
            "body": body,
            "url": url,
            "tag": tag,
            "user_id": user_id,
            "env": env_name,
            "is_test_event": bool(is_test_event),
            "timestamp": get_turkey_now_str(),
        }
        with _DEDUP_LOCK:
            _MOCK_PUSH_LOG.append(mock_record)
        logger.info("[MOCK PUSH - %s] Gerçek gönderim engellendi: %s (%s)", env_name, title, resolved_event_id)
        return {
            "sent": 0,
            "failed": 0,
            "removed": 0,
            "total_subs": 0,
            "mocked": True,
            "blocked_env": env_name,
            "event_id": resolved_event_id,
            "last_error": "",
        }

    subs = list_subscriptions(user_id=user_id)
    if not subs and user_id is not None:
        subs = list_subscriptions(user_id=None)
    if not subs:
        # Geçici ağ/kota hatasında abonelikleri 1 kez daha kontrol et
        time.sleep(0.6)
        subs = list_subscriptions(user_id=user_id) or list_subscriptions(user_id=None)
    if not subs:
        return {"sent": 0, "failed": 0, "removed": 0, "total_subs": 0, "event_id": resolved_event_id, "last_error": "Kayıtlı cihaz bulunamadı"}

    try:
        vapid = get_vapid_keys()
    except Exception as exc:
        return {"sent": 0, "failed": len(subs), "removed": 0, "total_subs": len(subs), "event_id": resolved_event_id, "last_error": str(exc)}
    priv_key = vapid["private_key"]
    vapid_obj = Vapid.from_pem(priv_key.encode("utf-8")) if "BEGIN " in priv_key else Vapid.from_string(priv_key)

    payload = json.dumps({
        "event_id": resolved_event_id,
        "title": title,
        "body": body,
        "url": url,
        "tag": tag,
        "timestamp": get_turkey_now_str("%H:%M"),
    }, ensure_ascii=False)

    sent = 0
    failed = 0
    removed = 0
    last_error = ""
    deliveries: List[Dict[str, Any]] = []

    from urllib.parse import urlparse as _urlparse

    for sub in subs:
        sub_info = {
            "endpoint": sub["endpoint"],
            "keys": sub["keys"],
        }
        ep_host = _urlparse(sub["endpoint"]).netloc
        push_headers: Dict[str, str] = {"Urgency": "high"}
        try:
            resp = webpush(
                subscription_info=sub_info,
                data=payload,
                vapid_private_key=vapid_obj,
                vapid_claims={"sub": _VAPID_CLAIMS_SUB},
                ttl=3600,
                timeout=15,
                headers=push_headers,
            )
            http_status = getattr(resp, "status_code", 201)
            sent += 1
            deliveries.append({
                "host": ep_host,
                "status": http_status,
                "ok": True,
                "device_label": str(sub.get("device_label") or "")[:60],
            })
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            resp_body = str(getattr(getattr(exc, "response", None), "text", "") or "")[:160]
            if status in (404, 410):
                remove_subscription(sub["endpoint"])
                removed += 1
                last_error = f"Abonelik süresi dolmuş (HTTP {status}), cihaz yenilenmeli."
            else:
                logger.warning("WebPush gönderim hatası (host=%s, status=%s): %s", ep_host, status, exc)
                failed += 1
                last_error = f"Push sunucusu hatası ({ep_host} HTTP {status or '?'})"
            deliveries.append({
                "host": ep_host,
                "status": status,
                "ok": False,
                "error": resp_body or last_error,
                "device_label": str(sub.get("device_label") or "")[:60],
            })
        except Exception as exc:
            logger.warning("WebPush beklenmeyen hata (host=%s): %s", ep_host, exc)
            failed += 1
            last_error = str(exc)
            deliveries.append({
                "host": ep_host,
                "status": None,
                "ok": False,
                "error": str(exc)[:160],
                "device_label": str(sub.get("device_label") or "")[:60],
            })

    return {
        "sent": sent,
        "failed": failed,
        "removed": removed,
        "total_subs": len(subs),
        "deliveries": deliveries,
        "event_id": resolved_event_id,
        "last_error": last_error,
    }


def format_sale_notification(
    items: List[Dict[str, Any]],
    total_amount: Optional[float] = None,
    channel: str = "magaza",
    customer_name: Optional[str] = None,
) -> tuple[str, str]:
    """Builds a concise Turkish title and body for a POS sale push notification."""
    calc_total = 0.0
    parts: List[str] = []
    total_qty = 0

    for it in items or []:
        name = str(it.get("product_name") or it.get("name") or f"Ürün #{it.get('product_id', '')}").strip()
        qty = float(it.get("quantity", 1) or 1)
        price = float(it.get("unit_price", 0) or 0)
        calc_total += qty * price
        total_qty += int(qty) if qty == int(qty) else 1
        qty_str = str(int(qty)) if qty == int(qty) else f"{qty:.2f}"
        if len(parts) < 3:
            parts.append(f"{name} x{qty_str}")

    final_total = float(total_amount) if total_amount is not None else calc_total
    title = f"💰 Yeni POS Satışı: {final_total:,.2f} ₺"

    items_summary = ", ".join(parts)
    if len(items or []) > 3:
        items_summary += f" (+{len(items) - 3} ürün)"

    channel_label = "İnternet" if str(channel).lower() in ("internet", "online", "web") else "Mağaza POS"
    time_str = get_turkey_now_str("%H:%M")
    body_parts = [p for p in [items_summary, customer_name, f"{channel_label} • {time_str}"] if p]
    return title, " | ".join(body_parts)


def send_sale_notification_async(
    items: List[Dict[str, Any]],
    total_amount: Optional[float] = None,
    channel: str = "magaza",
    customer_name: Optional[str] = None,
    user_id: Optional[int] = None,
    event_id: Optional[str] = None,
) -> None:
    """Dispatches a POS sale push notification in a background daemon thread (synchronously mocked in test/dev)."""
    title, body = format_sale_notification(
        items=items,
        total_amount=total_amount,
        channel=channel,
        customer_name=customer_name,
    )
    resolved_ev_id = str(event_id or "").strip() or f"sale:{user_id or 1}:{uuid.uuid4()}"
    sale_tag = f"pos-sale-{hashlib.sha256(resolved_ev_id.encode('utf-8')).hexdigest()[:10]}"

    # Test/dev ortamında arka plan thread'i başlatma (patch kaçışını %100 engeller)
    if not is_real_push_allowed():
        send_push_to_all(title=title, body=body, url="/", tag=sale_tag, user_id=user_id, event_id=resolved_ev_id)
        return

    def _worker():
        try:
            send_push_to_all(title=title, body=body, url="/", tag=sale_tag, user_id=user_id, event_id=resolved_ev_id)
        except Exception as exc:
            logger.warning("Arka plan satış bildirimi hatası: %s", exc)

    threading.Thread(target=_worker, daemon=True).start()
