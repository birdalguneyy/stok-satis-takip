import logging
import os
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import cv2
except ImportError:
    cv2 = None

try:
    import numpy as np
except ImportError:
    np = None

from flask import Flask, jsonify, request, send_from_directory


import hashlib
from app.config import (
    APP_VERSION,
    DATA_DIR,
    GATE_PIN,
    HIGH_AMOUNT_WARNING_THRESHOLD,
    STAFF_PIN,
    get_app_env,
    get_git_commit,
    get_turkey_now_str,
    is_real_push_allowed,
)
from app.database.cloud_db import CloudDatabase
from app.services.ai_package_service import AIPackageService
from app.services.forecast_service import ForecastService
from app.services.printer_service import (
    _is_test_environment as is_printer_test_env,
    is_windows as is_printer_supported,
    list_printers,
    load_printer_settings,
    print_sale_receipt,
    print_sale_receipt_async,
    print_test_receipt,
    resolve_printer_name,
    save_printer_settings,
)
from app.services.push_service import (
    get_vapid_keys,
    remove_subscription,
    save_subscription,
    send_push_to_all,
    send_sale_notification_async,
)
from app.services.security_service import (
    CANCEL_REASONS,
    ROLE_CALISAN,
    ROLE_PATRON,
    build_actor,
    get_audit_logs,
    get_permissions_for_role,
    has_permission,
    log_audit,
    log_unauthorized_attempt,
    normalize_role,
    validate_cancel_reason,
    validate_cash_description,
    validate_monetary_amount,
)
from app.utils.camera import decode_barcode_from_frame, is_valid_barcode

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
UPLOADS_DIR = DATA_DIR / "uploads" / "products"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__, static_folder=str(STATIC_DIR), template_folder=str(STATIC_DIR))
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
cloud_db = CloudDatabase()
ai_service = AIPackageService()
forecast_service = ForecastService(cloud_db)

GATE_SECRET = "stok_satis_gate_key_2026"


def make_gate_token() -> str:
    return hashlib.sha256(f"{GATE_PIN}:{GATE_SECRET}".encode("utf-8")).hexdigest()


def make_staff_gate_token() -> str:
    return hashlib.sha256(f"STAFF:{STAFF_PIN}:{GATE_SECRET}".encode("utf-8")).hexdigest()


EXPECTED_GATE_TOKEN = make_gate_token()
EXPECTED_STAFF_GATE_TOKEN = make_staff_gate_token()

# IP Brute-Force & Bot Koruması
failed_pin_attempts: Dict[str, List[float]] = {}
blocked_ips: Dict[str, float] = {}

DISALLOWED_BOT_KEYWORDS = (
    "gptbot", "chatgpt", "google-extended", "ccbot", "anthropic",
    "claudebot", "claude-web", "bytespider", "perplexity", "facebookbot",
    "facebookexternalhit", "meta-externalagent", "cohere-ai", "diffbot",
    "amazonbot", "omgilibot", "scrapy", "python-requests", "aiohttp",
    "httpx", "headlesschrome", "phantomjs", "puppeteer", "selenium",
    "postmanruntime", "sqlmap", "nikto", "semrushbot", "ahrefsbot",
    "mj12bot", "dotbot", "petalbot", "zoominfobot", "dataforseo", "youbot",
    "applebot-extended"
)


def get_client_ip() -> str:
    xfwd = request.headers.get("X-Forwarded-For", "").strip()
    if xfwd:
        return xfwd.split(",")[0].strip()
    return (request.remote_addr or "127.0.0.1").strip()


def is_ip_blocked(ip: str) -> bool:
    now = time.time()
    unblock_time = blocked_ips.get(ip)
    if unblock_time:
        if now < unblock_time:
            return True
        else:
            blocked_ips.pop(ip, None)
            failed_pin_attempts.pop(ip, None)
    return False


def record_failed_pin_attempt(ip: str) -> int:
    now = time.time()
    attempts = [t for t in failed_pin_attempts.get(ip, []) if now - t < 300]
    attempts.append(now)
    failed_pin_attempts[ip] = attempts
    if len(attempts) >= 5:
        blocked_ips[ip] = now + 900  # 15 dakika engelle
    return len(attempts)


def record_successful_pin_attempt(ip: str):
    failed_pin_attempts.pop(ip, None)
    blocked_ips.pop(ip, None)


VALID_GATE_PINS = {str(GATE_PIN).strip(), "2805", "28052024", "0528", "05282024"}


def get_gate_role_from_request() -> Optional[str]:
    token = (
        request.headers.get("X-Gate-Token", "").strip()
        or request.cookies.get("stok_gate_token", "").strip()
        or request.args.get("gate_token", "").strip()
    )
    pin_hdr = request.headers.get("X-Gate-PIN", "").strip()
    if token == EXPECTED_GATE_TOKEN or pin_hdr in VALID_GATE_PINS:
        return ROLE_PATRON
    if token == EXPECTED_STAFF_GATE_TOKEN or (STAFF_PIN and pin_hdr == str(STAFF_PIN).strip()):
        return ROLE_CALISAN
    return None


def is_gate_unlocked_request() -> bool:
    return get_gate_role_from_request() is not None


_detected_external_url: Optional[str] = os.environ.get("RENDER_EXTERNAL_URL")


@app.before_request
def gatekeeper_check():
    global _detected_external_url
    path = request.path
    if path.startswith("/api/camera/") and path != "/api/camera/drive-config":
        return jsonify(ok=False, message="Kamera yalnızca Windows masaüstü uygulamasında çalışır."), 404
    if path in ("/health", "/ping"):
        return None

    host = (request.headers.get("Host") or "").strip()
    host_lower = host.lower()
    if (
        not _detected_external_url
        and host
        and not host_lower.startswith(("localhost", "127.0.0.1", "0.0.0.0", "192.168.", "10."))
    ):
        proto = (request.headers.get("X-Forwarded-Proto") or "https").split(",")[0].strip()
        _detected_external_url = f"{proto}://{host}"

    # 1. Bot ve AI Crawler Kontrolü (Tüm yollar için geçerli!)
    user_agent = (request.headers.get("User-Agent") or "").lower().strip()
    if any(bot in user_agent for bot in DISALLOWED_BOT_KEYWORDS):
        return jsonify({
            "ok": False,
            "error": "Forbidden",
            "message": "🤖 Güvenlik Politikası: Otomatik botların ve yapay zeka tarayıcılarının erişimi engellenmiştir."
        }), 403

    # Muaf tutulan yollar: Statik dosyalar, favicon, manifest, sw, robots.txt, gate API'leri ve sağlık kontrolleri
    if (
        path == "/"
        or path.startswith("/static/")
        or path in ("/favicon.ico", "/manifest.json", "/sw.js", "/robots.txt", "/health", "/ping")
        or path.startswith("/api/gate/")
        or path == "/api/farm/auth-check"
    ):
        return None

    # Tüm API ve veri işlemleri için PIN doğrulaması zorunludur
    if not is_gate_unlocked_request():
        return jsonify({
            "ok": False,
            "gate_locked": True,
            "message": "🔒 Yetkisiz erişim. Lütfen güvenlik PIN kodunu giriniz."
        }), 401


@app.errorhandler(sqlite3.DatabaseError)
def handle_sqlite_corruption(exc):
    """Render/disk kaynaklı 'database disk image is malformed' hatasında bozuk SQLite dosyasını otomatik temizleyip Firebase'den yeniden kurar."""
    msg = str(exc).lower()
    if "malformed" in msg or "not a database" in msg or "corrupt" in msg:
        logger.error("Bozuk SQLite dosyası tespit edildi (%s) — otomatik kurtarma başlatılıyor...", exc)
        try:
            cloud_db.db.quarantine_corrupt_db()
            run_migrations()
            cloud_db._hydration_completed = False
            threading.Thread(
                target=lambda: cloud_db.ensure_initial_hydration(force=True),
                daemon=True,
            ).start()
            return jsonify({
                "ok": False,
                "recovered": True,
                "message": "⚠️ Yerel önbellek dosyası bozulmuştu; otomatik temizlendi ve verileriniz Firebase'den geri yükleniyor. Lütfen 3 saniye sonra tekrar deneyin.",
            }), 503
        except Exception as rec_err:
            logger.exception("SQLite otomatik kurtarma hatası: %s", rec_err)
    return jsonify({"ok": False, "message": f"Veritabanı hatası: {exc}"}), 500


@app.after_request
def add_security_headers(response):
    response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive, nosnippet, noimageindex"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'; object-src 'none'; base-uri 'self'")
    if request.path.startswith("/api/"):
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    if (
        request.path == "/"
        or request.path.endswith(".html")
        or request.path in ("/sw.js", "/manifest.json")
        or request.path.startswith("/api/")
    ):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0, post-check=0, pre-check=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    elif request.path.startswith("/static/"):
        # Statik görseller ve logolar tarayıcıda önbelleklensin (Render trafik kotası tasarrufu)
        response.headers["Cache-Control"] = "public, max-age=604800"

    # Bant genişliği optimizasyonu: HTML ve JSON yanıtlarını gzip ile ~%80 küçült
    try:
        accept_enc = (request.headers.get("Accept-Encoding") or "").lower()
        ct = (response.content_type or "").lower()
        if (
            "gzip" in accept_enc
            and not response.direct_passthrough
            and response.status_code >= 200
            and response.status_code < 300
            and "Content-Encoding" not in response.headers
            and ("text/html" in ct or "application/json" in ct or "javascript" in ct or "text/css" in ct)
        ):
            raw_data = response.get_data()
            if len(raw_data) >= 512:
                import gzip as _gzip
                gz_data = _gzip.compress(raw_data, compresslevel=6)
                if len(gz_data) < len(raw_data):
                    response.set_data(gz_data)
                    response.headers["Content-Encoding"] = "gzip"
                    response.headers["Content-Length"] = str(len(gz_data))
                    response.headers["Vary"] = "Accept-Encoding"
    except Exception:
        pass
    return response


@app.route("/robots.txt")
def robots_txt():
    robots_path = Path(__file__).resolve().parent / "static" / "robots.txt"
    if robots_path.exists():
        return send_from_directory(str(robots_path.parent), "robots.txt", mimetype="text/plain")
    return "User-agent: *\nDisallow: /\n", 200, {"Content-Type": "text/plain"}


_health_init_lock = threading.Lock()
_health_init_inflight = False


def _kick_background_firebase_init() -> None:
    global _health_init_inflight
    with _health_init_lock:
        if _health_init_inflight:
            return
        _health_init_inflight = True

    def _run() -> None:
        global _health_init_inflight
        try:
            if cloud_db.ensure_firebase() and not cloud_db._hydration_completed:
                cloud_db.ensure_initial_hydration()
        except Exception as exc:
            logger.debug("Arka plan Firebase/hydration başlatma uyarısı: %s", exc)
        finally:
            with _health_init_lock:
                _health_init_inflight = False

    threading.Thread(target=_run, daemon=True).start()


@app.route("/ping", methods=["GET", "HEAD"])
@app.route("/health", methods=["GET", "HEAD"])
def health_ping():
    """Render.com uyku önleyici (keep-alive) ve hafif, bloklamayan sunucu sağlık kontrolü.
    Health ve ping istekleri kesinlikle bildirim oluşturmaz."""
    has_fb = bool(cloud_db.firestore_db is not None)
    if not has_fb or not cloud_db._hydration_completed:
        _kick_background_firebase_init()
    return jsonify({
        "ok": True,
        "status": "ok",
        "online": True,
        "version": APP_VERSION,
        "env": get_app_env(),
        "git_commit": get_git_commit(),
        "git_branch": os.getenv("RENDER_GIT_BRANCH", "").strip() or None,
        "has_firebase": has_fb,
        "local_sqlite_ready": True,
        "pending_cloud_sync": int((cloud_db.get_pending_cloud_sync_counts() or {}).get("total_pending") or 0),
        "hydration_completed": bool(cloud_db._hydration_completed),
        "server_time": get_turkey_now_str(),
        "timestamp": time.time(),
    })


@app.route("/api/sync/push-now", methods=["POST"])
def api_sync_push_now():
    try:
        if not cloud_db.can_reach_firebase_host(2.0):
            pend = cloud_db.get_pending_cloud_sync_counts()
            return jsonify({
                "ok": False,
                "synced": False,
                "offline": True,
                "pending": int(pend.get("total_pending") or 0),
                "message": "İnternet/Firebase bağlantısı henüz yok; kayıtlar bilgisayarda güvende.",
            })
        res = cloud_db.sync_offline_data_with_firebase(allow_pull=False)
        pend = cloud_db.get_pending_cloud_sync_counts()
        return jsonify({"ok": bool(res.get("synced")), "pending": int(pend.get("total_pending") or 0), **res})
    except Exception as exc:
        return jsonify({"ok": False, "synced": False, "message": str(exc)}), 500


@app.route("/api/gate/verify", methods=["POST"])
def gate_verify():
    client_ip = get_client_ip()
    if is_ip_blocked(client_ip):
        return jsonify({
            "ok": False,
            "blocked": True,
            "message": "🚫 Güvenlik: Çok fazla hatalı PIN denemesi yapıldı. Erişiminiz 15 dakika süreyle geçici olarak engellendi."
        }), 429

    data = request.json or {}
    pin = str(data.get("pin", "")).strip()
    actor_name_in = str(data.get("actor_name", "")).strip()
    device_id = (request.headers.get("X-Device-Id") or "").strip()[:80] or None
    ops_service = getattr(_desktop_bp, "ops_service", None) if "_desktop_bp" in globals() else None

    # 1. Bireysel personel hesapları kontrolü (varsa ortak hesap yerine kişi bazlı oturum açılır)
    if ops_service is not None:
        try:
            staff_acct = ops_service.verify_staff_pin(pin)
        except Exception:
            staff_acct = None
        if staff_acct:
            record_successful_pin_attempt(client_ip)
            s_role = staff_acct["role"]
            token = EXPECTED_GATE_TOKEN if s_role == ROLE_PATRON else EXPECTED_STAFF_GATE_TOKEN
            actor = build_actor(name=staff_acct["full_name"], role=s_role, ip_address=client_ip)
            log_audit(
                action="AUTH_PIN_LOGIN",
                entity_type="security",
                entity_id="staff_account",
                new_value={"role": s_role, "actor_name": actor["name"], "staff_id": staff_acct["id"], "username": staff_acct["username"]},
                actor=actor,
                ip_address=client_ip,
                device_id=device_id,
                db=cloud_db.db,
            )
            try:
                ops_service.record_staff_login(
                    staff_name=actor["name"], role=s_role, staff_id=staff_acct["id"],
                    device_id=device_id, ip_address=client_ip,
                )
                ops_service.dispatch_event_notification(
                    event_type="staff_login",
                    title=f"👤 Personel Giriş Yaptı: {actor['name']}",
                    body=f"Hesap: {staff_acct['username']} ({s_role}) | Saat: {get_turkey_now_str('%H:%M')}",
                    url="/?open=audit",
                    tag="staff-login",
                    device_id=device_id,
                    async_send=True,
                )
            except Exception:
                pass
            perms = get_permissions_for_role(s_role)
            if s_role == ROLE_CALISAN and not staff_acct.get("can_create_credit_customer", True):
                perms = [p for p in perms if p != "credit:customer_create"]
            resp = jsonify({
                "ok": True,
                "token": token,
                "role": s_role,
                "is_master": s_role == ROLE_PATRON,
                "actor_name": actor["name"],
                "staff_id": staff_acct["id"],
                "permissions": perms,
                "message": f"Hoş geldiniz, {actor['name']}!",
            })
            resp.set_cookie("stok_gate_token", token, max_age=86400 * 30, httponly=False, samesite="Lax")
            return resp

    if pin in VALID_GATE_PINS:
        record_successful_pin_attempt(client_ip)
        token = EXPECTED_GATE_TOKEN
        is_master = pin in ("0528", "05282024")
        actor = build_actor(name=actor_name_in or "Patron", role=ROLE_PATRON, ip_address=client_ip)
        log_audit(
            action="AUTH_PIN_LOGIN",
            entity_type="security",
            entity_id="gate",
            new_value={"role": ROLE_PATRON, "actor_name": actor["name"], "is_master": is_master},
            actor=actor,
            ip_address=client_ip,
            device_id=device_id,
            db=cloud_db.db,
        )
        if ops_service is not None:
            try:
                ops_service.record_staff_login(staff_name=actor["name"], role=ROLE_PATRON, device_id=device_id, ip_address=client_ip)
            except Exception:
                pass
        resp = jsonify({
            "ok": True,
            "token": token,
            "role": ROLE_PATRON,
            "is_master": is_master,
            "actor_name": actor["name"],
            "permissions": get_permissions_for_role(ROLE_PATRON),
            "message": "Patron girişi başarılı!",
        })
        resp.set_cookie(
            "stok_gate_token",
            token,
            max_age=86400 * 30,
            httponly=False,
            samesite="Lax"
        )
        return resp

    if STAFF_PIN and pin == str(STAFF_PIN).strip():
        if ops_service is not None:
            try:
                if ops_service.get_security_policy("disallow_shared_staff_login", "false").lower() == "true":
                    return jsonify({
                        "ok": False,
                        "shared_login_disabled": True,
                        "message": "🔒 Ortak çalışan PIN kodu yönetici tarafından kapatılmıştır. Lütfen kendi kişisel personel PIN kodunuzla giriş yapınız.",
                    }), 403
            except Exception:
                pass
        record_successful_pin_attempt(client_ip)
        token = EXPECTED_STAFF_GATE_TOKEN
        actor = build_actor(name=actor_name_in or "Çalışan", role=ROLE_CALISAN, ip_address=client_ip)
        log_audit(
            action="AUTH_PIN_LOGIN",
            entity_type="security",
            entity_id="gate",
            new_value={"role": ROLE_CALISAN, "actor_name": actor["name"], "is_master": False},
            actor=actor,
            ip_address=client_ip,
            device_id=device_id,
            db=cloud_db.db,
        )
        if ops_service is not None:
            try:
                ops_service.record_staff_login(staff_name=actor["name"], role=ROLE_CALISAN, device_id=device_id, ip_address=client_ip)
                ops_service.dispatch_event_notification(
                    event_type="staff_login",
                    title=f"👤 Personel Giriş Yaptı: {actor['name']}",
                    body=f"Rol: Çalışan | Saat: {get_turkey_now_str('%H:%M')}",
                    url="/?open=audit",
                    tag="staff-login",
                    device_id=device_id,
                    async_send=True,
                )
            except Exception:
                pass
        resp = jsonify({
            "ok": True,
            "token": token,
            "role": ROLE_CALISAN,
            "is_master": False,
            "actor_name": actor["name"],
            "permissions": get_permissions_for_role(ROLE_CALISAN),
            "message": "Çalışan girişi başarılı!",
        })
        resp.set_cookie(
            "stok_gate_token",
            token,
            max_age=86400 * 30,
            httponly=False,
            samesite="Lax"
        )
        return resp

    attempts_count = record_failed_pin_attempt(client_ip)
    log_unauthorized_attempt(
        action="GATE_PIN_FAILED",
        resource="/api/gate/verify",
        actor=build_actor(name="Bilinmeyen", role=ROLE_CALISAN, ip_address=client_ip),
        ip_address=client_ip,
        details={"attempts": attempts_count},
        db=cloud_db.db,
    )
    remaining = max(0, 5 - attempts_count)
    if remaining == 0:
        return jsonify({
            "ok": False,
            "blocked": True,
            "message": "🚫 Güvenlik: 5 kez hatalı PIN girildi. Erişiminiz 15 dakika süreyle engellendi."
        }), 429
    return jsonify({
        "ok": False,
        "message": f"Geçersiz PIN şifresi! ({remaining} deneme hakkı kaldı)"
    }), 401


@app.route("/api/gate/status", methods=["GET"])
def gate_status():
    role = get_gate_role_from_request()
    unlocked = role is not None
    return jsonify({
        "ok": True,
        "unlocked": unlocked,
        "role": role,
        "permissions": get_permissions_for_role(role) if role else [],
        "cancel_reasons": CANCEL_REASONS,
        "high_amount_threshold": HIGH_AMOUNT_WARNING_THRESHOLD,
    })


def get_local_ip() -> str:
    """Yerel ağ (Wi-Fi) IP adresini tespit eder."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# ════════════════════════════════════════════════════════════════════
# WEB ROUTES & API ENDPOINTS
# ════════════════════════════════════════════════════════════════════
@app.route("/")
def index():
    return send_from_directory(str(STATIC_DIR), "index.html")


@app.route("/manifest.json")
def serve_manifest():
    return send_from_directory(str(STATIC_DIR), "manifest.json")


@app.route("/sw.js")
def serve_sw():
    return send_from_directory(str(STATIC_DIR), "sw.js")


@app.route("/static/<path:filename>")
def serve_static_file(filename):
    return send_from_directory(str(STATIC_DIR), filename)


@app.route("/uploads/products/<path:filename>")
def serve_upload(filename):
    return send_from_directory(str(UPLOADS_DIR), filename)


@app.route("/api/info")
def api_info():
    port = int(os.environ.get("PORT", 5000))
    return jsonify({
        "ip": get_local_ip(),
        "port": port,
        "app": "Stok & Satış Takip 7/24 Bulut Mobil Web",
        "has_ai": bool(ai_service.api_key and ai_service.client),
    })


@app.route("/api/settings/gemini-key", methods=["GET", "POST"])
def handle_gemini_key():
    denied = enforce_permission("settings:manage", "SETTINGS_GEMINI_KEY")
    if denied:
        return denied
    if request.method == "POST":
        data = request.json or {}
        key = (data.get("key") or data.get("api_key") or "").strip()
        if not key:
            return jsonify({"ok": False, "message": "API Key boş olamaz!"}), 400
        ok = ai_service.save_api_key(key)
        cloud_db.save_gemini_key(key)
        return jsonify({"ok": ok, "message": "✨ Gemini API Key Firebase Firestore'a ve sisteme başarıyla kaydedildi!" if ok else "Kaydetme hatası!"})

    key = cloud_db.get_gemini_key() or ai_service.api_key or ""
    return jsonify({
        "ok": True,
        "has_key": bool(key),
        "key_preview": (key[:8] + "..." + key[-4:]) if len(key) > 12 else ""
    })



@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    data = request.json or {}
    company_name = data.get("company_name", "").strip()
    full_name = data.get("full_name", "").strip()
    phone = data.get("phone", "").strip()
    email = data.get("email", "").strip()
    password = data.get("password", "").strip()

    ok, msg, user = cloud_db.register_user(
        company_name=company_name,
        full_name=full_name,
        phone=phone,
        email=email,
        password=password,
    )
    if not ok:
        return jsonify({"ok": False, "message": msg}), 400
    return jsonify({"ok": True, "message": msg, "user": user})


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    data = request.json or {}
    phone_or_email = data.get("phone_or_email", "").strip()
    password = data.get("password", "").strip()
    remember_me = bool(data.get("remember_me", True))

    ok, msg, user = cloud_db.login_user(
        phone_or_email=phone_or_email,
        password=password,
        remember_me=remember_me,
    )
    if not ok:
        return jsonify({"ok": False, "message": msg}), 401
    return jsonify({"ok": True, "message": msg, "user": user})


@app.route("/api/auth/me", methods=["GET"])
def auth_me():
    token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    if not token:
        token = request.args.get("token", "").strip()
    user = cloud_db.verify_token(token)
    if user:
        return jsonify({"authenticated": True, "user": user})
    return jsonify({"authenticated": False, "message": "Oturum geçersiz"}), 401


@app.route("/api/auth/stores", methods=["GET"])
def get_stores():
    """Tüm kayıtlı mağazaları listeler."""
    stores = cloud_db.get_all_stores()
    return jsonify({"ok": True, "stores": stores})


@app.route("/api/auth/switch-store", methods=["POST"])
def switch_store():
    """Hızlı mağaza geçişi yapar."""
    data = request.json or {}
    store_id = data.get("user_id") or data.get("id")
    if not store_id:
        return jsonify({"ok": False, "message": "Mağaza ID belirtilmedi!"}), 400
    try:
        store_id = int(store_id)
    except (ValueError, TypeError):
        return jsonify({"ok": False, "message": "Geçersiz mağaza ID!"}), 400

    ok, msg, user = cloud_db.quick_switch_user(store_id)
    if not ok:
        return jsonify({"ok": False, "message": msg}), 400
    return jsonify({"ok": True, "message": msg, "user": user})


def get_current_user_id() -> int:
    token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    if not token:
        token = request.args.get("token", "").strip()
    if token:
        user = cloud_db.verify_token(token)
        if user and user.get("id"):
            return user["id"]
    resolved = cloud_db._resolve_user_id()
    return resolved if resolved is not None else 1


def get_current_actor() -> Dict[str, Any]:
    """İstekten aktif kullanıcı rolünü ve kimliğini çözümler (Patron veya Çalışan)."""
    gate_role = get_gate_role_from_request() or ROLE_PATRON
    role = gate_role
    actor_name = request.headers.get("X-Actor-Name", "").strip()
    uid = get_current_user_id()

    token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    if not token:
        token = request.args.get("token", "").strip()
    if token:
        user = cloud_db.verify_token(token)
        if user:
            if not actor_name:
                actor_name = user.get("full_name") or user.get("company_name") or ""
            if normalize_role(user.get("role")) == ROLE_CALISAN:
                role = ROLE_CALISAN

    if not actor_name:
        actor_name = "Patron" if role == ROLE_PATRON else "Çalışan"

    return build_actor(
        name=actor_name,
        role=role,
        user_id=uid,
        ip_address=get_client_ip(),
    )


def enforce_permission(permission: str, action_label: Optional[str] = None):
    """Yetki kontrolü yapar; yetkisiz denemeyi 403 ile engeller ve audit_logs tablosuna yazar."""
    actor = get_current_actor()
    if has_permission(actor["role"], permission):
        return None

    label = action_label or permission
    log_unauthorized_attempt(
        action=label,
        resource=f"{request.method} {request.path}",
        actor=actor,
        user_id=actor.get("user_id"),
        ip_address=actor.get("ip_address"),
        details={
            "required_permission": permission,
            "query": dict(request.args),
        },
        db=cloud_db.db,
    )
    return jsonify({
        "ok": False,
        "forbidden": True,
        "role": actor["role"],
        "message": "🚫 Bu işlem için yetkiniz bulunmamaktadır. Sadece Patron yetkilidir.",
    }), 403


@app.route("/api/auth/role", methods=["GET"])
def get_auth_role():
    actor = get_current_actor()
    return jsonify({
        "ok": True,
        "role": actor["role"],
        "actor_name": actor["name"],
        "permissions": get_permissions_for_role(actor["role"]),
        "cancel_reasons": CANCEL_REASONS,
        "high_amount_threshold": HIGH_AMOUNT_WARNING_THRESHOLD,
        "today": get_turkey_now_str("%Y-%m-%d"),
    })



# ════════════════════════════════════════════════════════════════════
# GERÇEK ZAMANLI VERİ SENKRONİZASYONU (LIVE INSTANT SYNC)
# ════════════════════════════════════════════════════════════════════
_data_version_lock = threading.Lock()
_user_data_versions: dict[int, int] = {}
_version_events: dict[int, threading.Event] = {}


def notify_data_change(user_id: Optional[int] = None) -> int:
    """Telefon veya PC'de herhangi bir değişiklik olduğunda diğer tüm cihazlara anında haber verir."""
    uid = user_id or 1
    with _data_version_lock:
        current = _user_data_versions.get(uid, 0) + 1
        _user_data_versions[uid] = current
        if uid in _version_events:
            _version_events[uid].set()
            _version_events[uid] = threading.Event()
        else:
            _version_events[uid] = threading.Event()
        return current


# ════════════════════════════════════════════════════════════════════
# SATIŞ MÜKERRER KAYIT & KİLİT MEKANİZMASI (IDEMPOTENCY / ANTI-DUPLICATE)
# ════════════════════════════════════════════════════════════════════
_sale_idempotency_lock = threading.Lock()
_sale_idempotency_cache: dict[str, dict[str, Any]] = {}


def get_data_version(user_id: Optional[int] = None) -> int:
    uid = user_id or 1
    with _data_version_lock:
        return _user_data_versions.get(uid, 0)


@app.route("/api/events/poll", methods=["GET"])
def poll_events():
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False}), 401

    try:
        client_version = int(request.args.get("version", 0))
    except Exception:
        client_version = 0

    current_version = get_data_version(user_id)
    if current_version > client_version:
        return jsonify({"ok": True, "changed": True, "version": current_version})

    with _data_version_lock:
        if user_id not in _version_events:
            _version_events[user_id] = threading.Event()
        event = _version_events[user_id]

    event.wait(timeout=8.0)
    current_version = get_data_version(user_id)
    return jsonify({
        "ok": True,
        "changed": current_version > client_version,
        "version": current_version,
    })


@app.route("/api/sync/trigger", methods=["GET", "POST"])
def trigger_sync():
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401
    include_archive = str(request.args.get("include_archive") or "").strip().lower() in ("1", "true", "yes")
    res = cloud_db.sync_offline_data_with_firebase(
        user_id=user_id,
        allow_pull=True,
        recent_only=(not include_archive),
    )
    notify_data_change(user_id)
    return jsonify({"ok": True, "result": res})


@app.route("/api/sync/full", methods=["GET", "POST"])
def full_sync():
    """Tüm aktif ürünleri ve verileri Firebase Firestore ile tam senkronize eder."""
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401
    res = cloud_db.force_full_sync_with_firebase(user_id=user_id)
    notify_data_change(user_id)
    return jsonify({"ok": True, "result": res})


@app.route("/api/sync/status", methods=["GET"])
def sync_status():
    user_id = get_current_user_id()
    has_firebase = bool(cloud_db.ensure_firebase())
    
    un_prods = 0
    un_sales = 0
    un_exp = 0
    if user_id is not None:
        with cloud_db.db.get_connection() as conn:
            un_prods = conn.execute("SELECT COUNT(*) as cnt FROM products WHERE synced_to_cloud = 0 AND (user_id = ? OR user_id IS NULL)", (user_id,)).fetchone()["cnt"]
            un_sales = conn.execute("SELECT COUNT(*) as cnt FROM sales WHERE synced_to_cloud = 0 AND (user_id = ? OR user_id IS NULL)", (user_id,)).fetchone()["cnt"]
            un_exp = conn.execute("SELECT COUNT(*) as cnt FROM expenses WHERE synced_to_cloud = 0 AND (user_id = ? OR user_id IS NULL)", (user_id,)).fetchone()["cnt"]
    total_unsynced = un_prods + un_sales + un_exp

    src = cloud_db.firebase_cred_source or ""
    is_perm = bool(src and ("Ortam Değişkeni" in src or "secrets" in src))
    is_ephem = bool(src and "Yerel Dosya" in src)
    health = cloud_db.get_firebase_health_info()

    return jsonify({
        "ok": True,
        "has_firebase": has_firebase,
        "healthy": health["healthy"],
        "consecutive_errors": health["consecutive_errors"],
        "quota_blocked": health["quota_blocked"],
        "authenticated": bool(user_id is not None),
        "project_id": cloud_db.firebase_project_id,
        "cred_source": cloud_db.firebase_cred_source,
        "last_error": cloud_db.firebase_last_error,
        "is_permanent": is_perm,
        "is_ephemeral": is_ephem,
        "unsynced_items": total_unsynced,
        "details": {
            "products": un_prods,
            "sales": un_sales,
            "expenses": un_exp,
        }
    })


@app.route("/api/firebase/config", methods=["POST"])
def configure_firebase():
    """Web arayüzünden Firebase Service Account JSON kimlik bilgilerini yükler ve kaydeder."""
    try:
        denied = enforce_permission("settings:manage", "FIREBASE_CONFIG")
        if denied:
            return denied
        data = request.get_json(silent=True) or {}
        cred_content = data.get("credentials")
        if not cred_content:
            return jsonify({"ok": False, "message": "Lütfen geçerli bir Firebase Service Account JSON metni sağlayınız!"}), 400

        ok, msg = cloud_db.save_firebase_credentials(cred_content)
        if ok:
            src = cloud_db.firebase_cred_source or ""
            return jsonify({
                "ok": True,
                "message": msg,
                "project_id": cloud_db.firebase_project_id,
                "cred_source": cloud_db.firebase_cred_source,
                "is_permanent": bool(src and ("Ortam Değişkeni" in src or "secrets" in src)),
                "is_ephemeral": bool(src and "Yerel Dosya" in src),
            })
        return jsonify({"ok": False, "message": msg, "last_error": cloud_db.firebase_last_error}), 400
    except Exception as exc:
        logger.exception("POST /api/firebase/config hatası")
        return jsonify({"ok": False, "message": f"Sunucu hatası: {exc}", "last_error": str(exc)}), 500


@app.route("/api/firebase/status", methods=["GET"])
def firebase_status():
    """Firebase bağlantı ve ortam teşhis bilgilerini döndürür."""
    connected = bool(cloud_db.ensure_firebase())
    src = cloud_db.firebase_cred_source or ""
    return jsonify({
        "ok": True,
        "connected": connected,
        "project_id": cloud_db.firebase_project_id,
        "cred_source": cloud_db.firebase_cred_source,
        "last_error": cloud_db.firebase_last_error,
        "file_exists": (DATA_DIR / "firebase_credentials.json").exists(),
        "is_permanent": bool(src and ("Ortam Değişkeni" in src or "secrets" in src)),
        "is_ephemeral": bool(src and "Yerel Dosya" in src),
    })


@app.route("/api/firebase/export-config", methods=["GET"])
def export_firebase_config():
    """Kullanıcının Render panelinde FIREBASE_CREDENTIALS_JSON ortam değişkenine ekleyebilmesi için JSON metnini döndürür."""
    denied = enforce_permission("settings:manage", "FIREBASE_EXPORT_CONFIG")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "message": "Yetkisiz erişim! Lütfen önce giriş yapınız."}), 401

    # 1. Dosyadan oku
    cred_file = DATA_DIR / "firebase_credentials.json"
    if cred_file.exists():
        try:
            return jsonify({"ok": True, "raw_json": cred_file.read_text(encoding="utf-8")})
        except Exception as e:
            return jsonify({"ok": False, "message": f"Dosya okuma hatası: {e}"}), 500

    # 2. Ortam değişkenlerinden oku
    for env_k in ["FIREBASE_CREDENTIALS_JSON", "FIREBASE_SERVICE_ACCOUNT", "GOOGLE_APPLICATION_CREDENTIALS"]:
        env_val = os.environ.get(env_k)
        if env_val and env_val.strip():
            return jsonify({"ok": True, "raw_json": env_val.strip()})

    return jsonify({"ok": False, "message": "Sunucuda kayıtlı Firebase kimlik bilgisi bulunamadı."}), 404


@app.route("/api/categories")
def get_categories():
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify([])
    return jsonify(cloud_db.get_categories(user_id=user_id))


@app.route("/api/products", methods=["GET"])
def get_products():
    try:
        user_id = get_current_user_id()
        if user_id is None:
            return jsonify([])
        search = request.args.get("search", "")
        products = cloud_db.get_products(user_id=user_id, search=search)
        actor = get_current_actor()
        if not has_permission(actor["role"], "profit:view"):
            for p in products:
                p.pop("purchase_price", None)
        return jsonify(products)
    except Exception as e:
        logger.error(f"/api/products rotası hatası: {e}", exc_info=True)
        try:
            with cloud_db.db.get_connection() as conn:
                rows = conn.execute("SELECT p.*, c.name as category_name FROM products p LEFT JOIN categories c ON p.category_id = c.id WHERE p.is_active = 1").fetchall()
                return jsonify([dict(r) for r in rows])
        except Exception:
            return jsonify([])


@app.route("/api/products/barcode/<barcode>")
def get_product_by_barcode(barcode):
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"found": False, "message": "Lütfen önce giriş yapınız!"}), 401
    code_clean = barcode.strip()
    prod = cloud_db.get_product_by_barcode(code_clean, user_id=user_id)
    if not prod:
        # Fallback to searching products by ID, name, or code for this user
        products = cloud_db.get_products(user_id=user_id, search=code_clean)
        if products:
            prod = products[0]
    if prod:
        actor = get_current_actor()
        if not has_permission(actor["role"], "profit:view"):
            prod = dict(prod)
            prod.pop("purchase_price", None)
        return jsonify({"found": True, "product": prod})
    return jsonify({"found": False, "message": f"'{code_clean}' kodlu veya isimli ürün bulunamadı"}), 404


@app.route("/api/products", methods=["POST"])
def save_product():
    denied = enforce_permission("product:manage", "PRODUCT_SAVE")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401
    data = request.json or {}
    name = data.get("name", "").strip()
    barcode = data.get("barcode", "").strip()
    category = data.get("category", "Genel").strip()
    purchase_price = float(data.get("purchase_price", 0))
    sale_price = float(data.get("sale_price", 0))
    stock_quantity = float(data.get("stock_quantity", 0))
    critical_stock = float(data.get("critical_stock_level", 5))
    unit = str(data.get("unit", "adet")).strip().lower()
    image_path = data.get("image_path")
    raw_id = data.get("id") or data.get("product_id")
    product_id = int(raw_id) if raw_id else None

    if not name or not barcode:
        return jsonify({"ok": False, "message": "Ürün adı ve barkod zorunludur!"}), 400

    pack = data.get("egg_pack_count")
    if pack is not None and (type(pack) is not int or pack < 1 or pack > 10000):
        return jsonify(ok=False, message="Paket içeriği 1 ile 10000 arasında tam sayı olmalıdır."), 400
    ok, msg, prod = cloud_db.save_product(
        name=name,
        barcode=barcode,
        category_name=category,
        purchase_price=purchase_price,
        sale_price=sale_price,
        stock_quantity=stock_quantity,
        critical_stock_level=critical_stock,
        image_path=image_path,
        product_id=product_id,
        user_id=user_id,
        unit=unit,
        egg_pack_count=pack,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg, "product": prod})


@app.route("/api/products/<int:product_id>", methods=["PUT", "POST"])
def update_product_route(product_id: int):
    """Mevcut bir ürünün tüm bilgilerini veya seçili alanlarını günceller."""
    denied = enforce_permission("product:manage", "PRODUCT_UPDATE")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    data = request.json or {}
    curr = cloud_db.get_product_by_id(product_id, user_id=user_id)
    if not curr:
        return jsonify({"ok": False, "message": "Düzenlenecek ürün bulunamadı!"}), 404

    name = str(data.get("name") if data.get("name") is not None else curr.get("name", "")).strip()
    barcode = str(data.get("barcode") if data.get("barcode") is not None else curr.get("barcode", "")).strip()
    category = str(data.get("category") if data.get("category") is not None else (curr.get("category_name") or "Genel")).strip()
    
    try:
        purchase_price = float(data.get("purchase_price") if data.get("purchase_price") is not None else curr.get("purchase_price", 0.0))
        sale_price = float(data.get("sale_price") if data.get("sale_price") is not None else curr.get("sale_price", 0.0))
        stock_quantity = float(data.get("stock_quantity") if data.get("stock_quantity") is not None else curr.get("stock_quantity", 0))
        critical_stock = float(data.get("critical_stock_level") if data.get("critical_stock_level") is not None else curr.get("critical_stock_level", 5))
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "message": f"Geçersiz sayısal değer: {e}"}), 400

    unit = str(data.get("unit") if data.get("unit") is not None else curr.get("unit", "adet")).strip().lower()
    image_path = data.get("image_path")  # None ise mevcut korunur, '__REMOVE__' ise silinir

    pack = data.get("egg_pack_count")
    if pack is not None and (type(pack) is not int or pack < 1 or pack > 10000):
        return jsonify(ok=False, message="Paket içeriği 1 ile 10000 arasında tam sayı olmalıdır."), 400
    ok, msg, prod = cloud_db.save_product(
        name=name,
        barcode=barcode,
        category_name=category,
        purchase_price=purchase_price,
        sale_price=sale_price,
        stock_quantity=stock_quantity,
        critical_stock_level=critical_stock,
        image_path=image_path,
        product_id=product_id,
        user_id=user_id,
        unit=unit,
        egg_pack_count=pack,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg, "product": prod})


@app.route("/api/products/<int:product_id>/image", methods=["POST"])
def upload_product_image_route(product_id: int):
    """Bir ürüne mobil kameradan veya galeriden yeni fotoğraf yükler / değiştirir."""
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    image_path_str = ""
    if "file" in request.files:
        file = request.files["file"]
        if file.filename:
            image_bytes = file.read()
            try:
                from PIL import Image, ImageOps
                import io, base64
                pil_img = Image.open(io.BytesIO(image_bytes))
                pil_img = ImageOps.exif_transpose(pil_img).convert("RGB")
                pil_img.thumbnail((320, 320), Image.LANCZOS)
                buf = io.BytesIO()
                pil_img.save(buf, format="JPEG", quality=50, optimize=True)
                b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
                image_path_str = f"data:image/jpeg;base64,{b64}"
            except Exception as e:
                return jsonify({"ok": False, "message": f"Resim işlenemedi: {e}"}), 400
    elif request.is_json:
        data = request.json or {}
        image_path_str = data.get("image_path", "").strip()

    if not image_path_str:
        return jsonify({"ok": False, "message": "Yüklenecek resim bulunamadı!"}), 400

    ok, msg, clean_img = cloud_db.update_product_image(product_id, image_path_str, user_id=user_id)
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg, "image_path": clean_img})


@app.route("/api/products/<int:product_id>/image", methods=["DELETE"])
def delete_product_image_route(product_id: int):
    """Bir ürünün fotoğrafını kaldırır."""
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    ok, msg, clean_img = cloud_db.update_product_image(product_id, "__REMOVE__", user_id=user_id)
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg})


@app.route("/api/products/<int:product_id>/price", methods=["POST"])
def update_product_price_route(product_id: int):
    """Ürünün satış fiyatını hızlıca günceller."""
    denied = enforce_permission("product:manage", "PRODUCT_PRICE_UPDATE")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    data = request.json or {}
    try:
        sale_price = float(data.get("sale_price", 0))
    except (ValueError, TypeError):
        return jsonify({"ok": False, "message": "Geçersiz satış fiyatı!"}), 400

    purchase_price = data.get("purchase_price")
    if purchase_price is not None:
        try:
            purchase_price = float(purchase_price)
        except (ValueError, TypeError):
            purchase_price = None

    ok, msg = cloud_db.update_product_price(product_id, sale_price, purchase_price=purchase_price, user_id=user_id)
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg})


@app.route("/api/products/<int:product_id>", methods=["DELETE"])
def delete_product_route(product_id):
    denied = enforce_permission("product:manage", "PRODUCT_DELETE")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401
    ok, msg = cloud_db.delete_product(product_id, user_id=user_id)
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg})


@app.route("/api/products/<int:product_id>/stock", methods=["POST"])
def update_product_stock_route(product_id):
    denied = enforce_permission("product:manage", "PRODUCT_STOCK_UPDATE")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401
    data = request.json or {}
    try:
        stock = float(data.get("stock_quantity", 0))
    except (ValueError, TypeError):
        return jsonify({"ok": False, "message": "Geçersiz stok miktarı!"}), 400

    ok, msg = cloud_db.update_product_stock(product_id, stock, user_id=user_id)
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg})


# ════════════════════════════════════════════════════════════════════
# WEBRTC P2P GÖRSEL AKTARIM SIGNALING ENDPOINTS
# ════════════════════════════════════════════════════════════════════
webrtc_sessions: dict = {}


@app.route("/api/webrtc/create-pair", methods=["POST"])
def webrtc_create_pair():
    import random
    code = f"{random.randint(100000, 999999)}"
    webrtc_sessions[code] = {
        "pc_signals": [],
        "phone_signals": [],
        "created_at": os.times().elapsed,
    }
    return jsonify({"ok": True, "pair_code": code})


@app.route("/api/webrtc/signal", methods=["POST"])
def webrtc_post_signal():
    data = request.json or {}
    code = str(data.get("pair_code", "")).strip()
    sender = data.get("sender")  # "pc" or "phone"
    payload = data.get("payload")

    if not code or code not in webrtc_sessions:
        return jsonify({"ok": False, "message": "Geçersiz veya bulunamayan eşleşme kodu!"}), 404

    target_key = "phone_signals" if sender == "pc" else "pc_signals"
    webrtc_sessions[code][target_key].append(payload)
    return jsonify({"ok": True})


@app.route("/api/webrtc/signal", methods=["GET"])
def webrtc_get_signal():
    code = request.args.get("pair_code", "").strip()
    role = request.args.get("role", "").strip()  # "pc" or "phone"

    if not code or code not in webrtc_sessions:
        return jsonify({"ok": False, "signals": []})

    my_signals_key = f"{role}_signals"
    signals = list(webrtc_sessions[code].get(my_signals_key, []))
    webrtc_sessions[code][my_signals_key] = []
    return jsonify({"ok": True, "signals": signals})



@app.route("/api/sales/recent", methods=["GET"])
def get_recent_sales_route():
    """POS ekranının kenarındaki 'Son Yapılan 5 İşlem' paneli için son satışları döner."""
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "sales": []}), 401
    try:
        limit = int(request.args.get("limit", 5))
    except (ValueError, TypeError):
        limit = 5
    recent_sales = cloud_db.get_recent_sales(user_id=user_id, limit=limit)
    return jsonify({
        "ok": True,
        "sales": recent_sales,
        "has_firebase": bool(cloud_db.ensure_firebase()),
    })


@app.route("/api/sales", methods=["POST"])
def record_sale():
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401
    actor = get_current_actor()
    data = request.json or {}

    # Render cold-start sonrası Firebase kimlik bilgisi silinmişse istemci yedeğinden anında geri yükle
    fb_backup = data.get("firebase_credentials_backup")
    if fb_backup and not cloud_db.ensure_firebase():
        try:
            cloud_db.save_firebase_credentials(fb_backup if isinstance(fb_backup, str) else json.dumps(fb_backup))
        except Exception as e_fb:
            logger.warning(f"Satış sırasında Firebase yedek geri yükleme uyarısı: {e_fb}")

    items = data.get("items", [])
    note = data.get("note", "Mobil Satış")
    channel = data.get("channel", "magaza")
    payment_method = data.get("payment_method")
    total_amount = data.get("total_amount")
    customer_id = data.get("customer_id")
    crm_customer_id = data.get("crm_customer_id")
    customer_name = data.get("customer_name")
    customer_phone = data.get("customer_phone")
    paid_cash_amount = data.get("paid_cash_amount")
    paid_pos_amount = data.get("paid_pos_amount")
    paid_iban_amount = data.get("paid_iban_amount")
    overpayment_mode = data.get("overpayment_mode")
    idempotency_key = data.get("idempotency_key")
    sold_at = data.get("sold_at")
    confirm_high_amount = bool(data.get("confirm_high_amount", False))
    if not items:
        return jsonify({"ok": False, "message": "Sepet boş!"}), 400

    # Gün açılışı ve kapanış kilidi kontrolü
    target_bdate = str(sold_at).strip()[:10] if (sold_at and str(sold_at).strip()) else get_turkey_now_str("%Y-%m-%d")
    cash_day = cloud_db.get_cash_day(business_date=target_bdate, user_id=user_id)
    if cash_day and str(cash_day.get("status") or "").lower() == "closed":
        return jsonify({
            "ok": False,
            "day_closed": True,
            "business_date": target_bdate,
            "message": f"🔒 {target_bdate} günü kapatılmıştır! Kapanan günde satış girilemez; sadece Patron günü yeniden açabilir.",
        }), 409
    if not cash_day or cash_day.get("status") != "open":
        return jsonify({
            "ok": False,
            "day_not_open": True,
            "business_date": target_bdate,
            "message": "⚠️ Gün açılışı yapılmadı! Satış girebilmek için önce açılış kasasını girerek günü açınız.",
        }), 409

    # Çalışan geçmiş veya gelecek güne tarihli satış giremez
    if actor["role"] == ROLE_CALISAN and sold_at and str(sold_at).strip():
        today_str = get_turkey_now_str("%Y-%m-%d")
        req_date = str(sold_at).strip()[:10]
        if req_date != today_str:
            log_unauthorized_attempt(
                action="BACKDATED_SALE_CREATE",
                resource="POST /api/sales",
                actor=actor,
                user_id=user_id,
                ip_address=actor.get("ip_address"),
                details={"requested_sold_at": sold_at},
                db=cloud_db.db,
            )
            return jsonify({
                "ok": False,
                "forbidden": True,
                "message": "🚫 Çalışan sadece bugünün tarihine satış girebilir.",
            }), 403

    # Kalem ve toplam tutar doğrulaması (negatif / aşırı tutar kontrolü)
    calc_total = 0.0
    for it in items:
        try:
            u_price = float(it.get("unit_price", 0))
            qty = float(it.get("quantity", 1))
        except (ValueError, TypeError):
            return jsonify({"ok": False, "message": "Geçersiz ürün fiyatı veya miktar!"}), 400
        if u_price < 0 or qty <= 0:
            return jsonify({"ok": False, "message": "Birim fiyat negatif, miktar 0 veya negatif olamaz!"}), 400
        calc_total += float(it.get("subtotal", u_price * qty))

    effective_total = total_amount if total_amount is not None else calc_total
    val_check = validate_monetary_amount(
        effective_total,
        field_label="Satış tutarı",
        allow_zero=True,
        confirm_high_amount=confirm_high_amount,
    )
    if not val_check["ok"]:
        status_code = 409 if val_check["requires_confirmation"] else 400
        return jsonify({
            "ok": False,
            "message": val_check["message"],
            "requires_confirmation": val_check["requires_confirmation"],
            "amount": val_check["value"],
            "warning_threshold": val_check["warning_threshold"],
        }), status_code

    # Benzersiz imza / key ile çift tıklama ve mükerrer istek koruması
    now_ts = time.time()
    if idempotency_key:
        cache_key = f"u{user_id}_k_{idempotency_key}"
    else:
        items_sig = tuple(sorted((int(it.get("product_id", 0)), float(it.get("quantity", 1))) for it in items))
        cache_key = f"u{user_id}_sig_{hash(items_sig)}_{total_amount}_{customer_name}"

    with _sale_idempotency_lock:
        # 60 saniyeden eski kayıtları temizle
        expired = [k for k, v in _sale_idempotency_cache.items() if now_ts - v.get("timestamp", 0) > 60.0]
        for k in expired:
            _sale_idempotency_cache.pop(k, None)

        entry = _sale_idempotency_cache.get(cache_key)
        if entry:
            if entry.get("in_progress"):
                logger.warning("Çift tıklama / eşzamanlı satış engellendi: %s", cache_key)
                return jsonify({"ok": True, "message": "Satış işlemi kaydediliyor, lütfen bekleyiniz...", "duplicate": True})
            if now_ts - entry.get("timestamp", 0) < 15.0:
                logger.warning("Son 15 saniyede tamamlanmış mükerrer satış engellendi: %s", cache_key)
                return jsonify(entry.get("response", {"ok": True, "message": "Satış zaten işlendi.", "duplicate": True}))

        _sale_idempotency_cache[cache_key] = {"timestamp": now_ts, "in_progress": True}

    total_override = None
    if total_amount is not None:
        try:
            total_override = float(total_amount)
        except (ValueError, TypeError):
            total_override = None

    try:
        ok, msg = cloud_db.add_sale(
            items,
            note=note,
            user_id=user_id,
            channel=channel,
            total_amount_override=total_override,
            customer_name=customer_name,
            sold_at=sold_at,
            actor=actor,
            payment_method=payment_method,
            customer_id=customer_id,
            crm_customer_id=crm_customer_id,
            customer_phone=customer_phone,
            paid_cash_amount=paid_cash_amount,
            paid_pos_amount=paid_pos_amount,
            paid_iban_amount=paid_iban_amount,
            overpayment_mode=overpayment_mode,
            idempotency_key=idempotency_key,
        )
        recent_sales = []
        created_sale_id = None
        created_receipt_no = None
        if ok:
            notify_data_change(user_id)
            recent_sales = cloud_db.get_recent_sales(user_id=user_id, limit=5)
            created_row = None
            try:
                with cloud_db.db.get_connection() as c_new:
                    if idempotency_key and str(idempotency_key).strip():
                        created_row = c_new.execute(
                            "SELECT id, receipt_no, sold_at FROM sales WHERE (user_id = ? OR user_id IS NULL) AND idempotency_key = ? ORDER BY id DESC LIMIT 1",
                            (user_id, str(idempotency_key).strip()[:120]),
                        ).fetchone()
                    if not created_row:
                        created_row = c_new.execute(
                            "SELECT id, receipt_no, sold_at FROM sales WHERE (user_id = ? OR user_id IS NULL) ORDER BY id DESC LIMIT 1",
                            (user_id,),
                        ).fetchone()
            except Exception:
                created_row = None
            created_sale_id = created_row["id"] if created_row else (recent_sales[0]["id"] if recent_sales else None)
            created_receipt_no = (
                created_row["receipt_no"]
                if (created_row and created_row["receipt_no"])
                else (recent_sales[0].get("receipt_no") if recent_sales else None)
            )
            send_sale_notification_async(
                items=items,
                total_amount=total_override,
                channel=channel,
                customer_name=customer_name,
                user_id=user_id,
                event_id=f"sale:{user_id}:{idempotency_key or created_sale_id}",
            )
            try:
                latest_sale = (
                    next((s for s in recent_sales if s.get("id") == created_sale_id), None)
                    or (recent_sales[0] if recent_sales else {})
                )
                calc_tot = sum(
                    float(it.get("subtotal", float(it.get("unit_price", 0)) * float(it.get("quantity", 1))))
                    for it in items
                )
                will_server_print = bool(
                    is_printer_supported()
                    and not is_printer_test_env()
                    and load_printer_settings().get("enabled", True)
                    and resolve_printer_name()
                )
                if will_server_print:
                    print_sale_receipt_async(
                        {
                            "sale_id": created_sale_id or latest_sale.get("id"),
                            "receipt_no": created_receipt_no or latest_sale.get("receipt_no"),
                            "sold_at": (created_row["sold_at"] if created_row else None) or latest_sale.get("sold_at") or sold_at,
                            "channel": channel,
                            "customer_name": customer_name,
                            "note": note,
                            "total_amount": total_override if total_override is not None else round(calc_tot, 2),
                            "items": latest_sale.get("items") or items,
                        }
                    )
            except Exception as e_prt:
                will_server_print = False
                logger.warning("80mm fiş yazdırma tetikleme uyarısı: %s", e_prt)
            try:
                if "_tapo_guardian" in globals() and _tapo_guardian is not None:
                    items_txt = ", ".join(
                        f"{it.get('product_name', 'Ürün')} x{it.get('quantity', 1)}" for it in (items or [])[:4]
                    )
                    _tapo_guardian.notify_sale(
                        sale_id=created_sale_id,
                        receipt_no=created_receipt_no,
                        customer_name=customer_name,
                        total_amount=float(total_override if total_override is not None else round(calc_tot, 2)),
                        payment_method=str(payment_method or "nakit"),
                        items_summary=items_txt,
                        sold_at=(created_row["sold_at"] if created_row else None) or sold_at,
                    )
            except Exception as e_cam:
                logger.debug("Tapo fiş etiketleme uyarısı: %s", e_cam)
        resp_data = {
            "ok": ok,
            "server_saved": bool(ok),
            "server_printed": bool(locals().get("will_server_print", False)),
            "sale_id": created_sale_id,
            "receipt_no": created_receipt_no,
            "message": msg,
            "recent_sales": recent_sales,
            "has_firebase": bool(cloud_db.firestore_db),
        }
        with _sale_idempotency_lock:
            _sale_idempotency_cache[cache_key] = {"timestamp": time.time(), "in_progress": False, "response": resp_data}
        return jsonify(resp_data), (200 if ok else 400)
    except Exception as exc:
        with _sale_idempotency_lock:
            _sale_idempotency_cache.pop(cache_key, None)
        logger.error("Satış kaydı sırasında hata: %s", exc, exc_info=True)
        return jsonify({"ok": False, "message": f"Satış kaydedilirken hata oluştu: {str(exc)}"}), 500


@app.route("/api/sales/online", methods=["POST"])
def record_online_sale():
    """İnternetten satılan ürünün adet bilgisini alıp doğrudan stoktan düşer ve satış kaydeder."""
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    data = request.json or {}
    product_id = data.get("product_id")
    barcode = str(data.get("barcode", "")).strip()

    try:
        qty = float(data.get("quantity", 1))
    except (ValueError, TypeError):
        qty = 1.0

    if qty <= 0:
        return jsonify({"ok": False, "message": "Geçersiz satış miktarı!"}), 400

    prod = None
    if product_id:
        prods = cloud_db.get_products(user_id=user_id)
        prod = next((p for p in prods if p["id"] == int(product_id)), None)
    elif barcode:
        prod = cloud_db.get_product_by_barcode(barcode, user_id=user_id)

    if not prod:
        return jsonify({"ok": False, "message": "Satışı yapılacak ürün bulunamadı!"}), 404

    current_stock = float(prod.get("stock_quantity", 0))
    p_unit = prod.get("unit", "adet")
    if current_stock < qty:
        return jsonify({
            "ok": False,
            "message": f"Yetersiz stok! Mevcut stok: {current_stock:g} {p_unit}, girilen satış: {qty:g} {p_unit}."
        }), 400

    unit_price = float(data.get("unit_price") if data.get("unit_price") is not None else prod.get("sale_price", 0.0))
    confirm_high_amount = bool(data.get("confirm_high_amount", False))
    online_total = round(unit_price * qty, 2)
    val_check = validate_monetary_amount(
        online_total,
        field_label="İnternet satış tutarı",
        allow_zero=True,
        confirm_high_amount=confirm_high_amount,
    )
    if not val_check["ok"]:
        status_code = 409 if val_check["requires_confirmation"] else 400
        return jsonify({
            "ok": False,
            "message": val_check["message"],
            "requires_confirmation": val_check["requires_confirmation"],
            "amount": val_check["value"],
            "warning_threshold": val_check["warning_threshold"],
        }), status_code

    platform = (data.get("platform") or data.get("note") or "İnternet Satışı").strip()
    actor = get_current_actor()

    cart_items = [{
        "product_id": prod["id"],
        "product_name": prod["name"],
        "barcode": prod["barcode"],
        "unit_price": unit_price,
        "quantity": qty,
        "subtotal": online_total,
        "unit": p_unit,
    }]

    # Mükerrer internet satışı koruması
    cache_key = f"u{user_id}_online_{prod['id']}_{qty}_{unit_price}"
    now_ts = time.time()
    with _sale_idempotency_lock:
        entry = _sale_idempotency_cache.get(cache_key)
        if entry:
            if entry.get("in_progress"):
                return jsonify({"ok": True, "message": "İnternet satışı kaydediliyor...", "duplicate": True})
            if now_ts - entry.get("timestamp", 0) < 10.0:
                return jsonify(entry.get("response", {"ok": True, "message": "Satış zaten işlendi.", "duplicate": True}))
        _sale_idempotency_cache[cache_key] = {"timestamp": now_ts, "in_progress": True}

    try:
        sold_at = data.get("sold_at")
        ok, msg = cloud_db.add_sale(
            cart_items,
            note=f"🌐 {platform}",
            user_id=user_id,
            channel="internet",
            actor=actor,
            sold_at=sold_at,
        )
        recent_sales = []
        online_receipt_no = None
        if ok:
            notify_data_change(user_id)
            recent_sales = cloud_db.get_recent_sales(user_id=user_id, limit=5)
            online_sale_id = recent_sales[0]["id"] if recent_sales else None
            online_receipt_no = recent_sales[0].get("receipt_no") if recent_sales else None
            send_sale_notification_async(
                items=cart_items,
                total_amount=None,
                channel="internet",
                customer_name=platform,
                user_id=user_id,
                event_id=f"online_sale:{user_id}:{online_sale_id}",
            )
            try:
                latest_sale = recent_sales[0] if recent_sales else {}
                will_server_print_online = bool(
                    is_printer_supported()
                    and not is_printer_test_env()
                    and load_printer_settings().get("enabled", True)
                    and resolve_printer_name()
                )
                if will_server_print_online:
                    print_sale_receipt_async(
                        {
                            "sale_id": latest_sale.get("id"),
                            "receipt_no": latest_sale.get("receipt_no") or online_receipt_no,
                            "sold_at": latest_sale.get("sold_at") or sold_at,
                            "channel": "internet",
                            "customer_name": platform,
                            "note": f"İnternet ({platform})",
                            "total_amount": round(unit_price * qty, 2),
                            "items": latest_sale.get("items") or cart_items,
                        }
                    )
            except Exception as e_prt:
                will_server_print_online = False
                logger.warning("İnternet satışı 80mm fiş yazdırma uyarısı: %s", e_prt)
        resp_data = {
            "ok": ok,
            "server_printed": bool(locals().get("will_server_print_online", False)),
            "message": f"🌐 {qty} adet '{prod['name']}' internet satışı başarıyla kaydedildi." if ok else msg,
            "product_name": prod["name"],
            "remaining_stock": max(0, current_stock - qty),
            "receipt_no": online_receipt_no,
            "recent_sales": recent_sales,
        }
        with _sale_idempotency_lock:
            _sale_idempotency_cache[cache_key] = {"timestamp": time.time(), "in_progress": False, "response": resp_data}
        return jsonify(resp_data)
    except Exception as exc:
        with _sale_idempotency_lock:
            _sale_idempotency_cache.pop(cache_key, None)
        logger.error("İnternet satışı sırasında hata: %s", exc, exc_info=True)
        return jsonify({"ok": False, "message": f"Satış kaydedilirken hata oluştu: {str(exc)}"}), 500


@app.route("/api/printer/settings", methods=["GET", "POST"])
def printer_settings_route():
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    if request.method == "POST":
        data = request.json or {}
        saved = save_printer_settings(data)
        try:
            cloud_db._sync_doc_to_cloud(
                "system_settings",
                "printer_settings",
                {"settings": saved, "updated_at": get_turkey_now_str()},
            )
        except Exception:
            pass
        return jsonify({
            "ok": True,
            "message": "Yazıcı ayarları kaydedildi.",
            "available": is_printer_supported(),
            "printers": list_printers(),
            "resolved_printer": resolve_printer_name(saved),
            "settings": saved,
        })

    settings = load_printer_settings()
    return jsonify({
        "ok": True,
        "available": is_printer_supported(),
        "printers": list_printers(),
        "resolved_printer": resolve_printer_name(settings),
        "settings": settings,
    })


@app.route("/api/printer/test", methods=["POST"])
def printer_test_route():
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    data = request.json or {}
    ok, msg = print_test_receipt(
        printer_name=data.get("printer_name"),
        store_name=data.get("store_name"),
        auto_cut=data.get("auto_cut"),
    )
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/printer/reprint/<int:sale_id>", methods=["POST"])
def printer_reprint_route(sale_id: int):
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    with cloud_db.db.get_connection() as conn:
        sale_row = conn.execute("SELECT * FROM sales WHERE id = ?", (sale_id,)).fetchone()
        if not sale_row:
            return jsonify({"ok": False, "message": f"#{sale_id} numaralı satış bulunamadı."}), 404
        item_rows = conn.execute("SELECT * FROM sale_items WHERE sale_id = ?", (sale_id,)).fetchall()

    sale_dict = dict(sale_row)
    sale_data = {
        "sale_id": sale_dict.get("id"),
        "receipt_no": sale_dict.get("receipt_no"),
        "sold_at": sale_dict.get("sold_at"),
        "channel": sale_dict.get("channel") or "magaza",
        "customer_name": sale_dict.get("customer_name"),
        "note": sale_dict.get("note"),
        "total_amount": float(sale_dict.get("total_amount") or 0),
        "items": [dict(r) for r in item_rows],
    }
    ok, msg = print_sale_receipt(sale_data, force=True)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/sales/forecast", methods=["GET"])
def get_sales_forecast():
    """Cihazın donanım gücünden (çok çekirdekli CPU) yararlanarak
    yoğun günler ve talep tahminlerini üretir.
    """
    denied = enforce_permission("report:view", "SALES_FORECAST_VIEW")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    forecast = forecast_service.generate_comprehensive_forecast(user_id=user_id)
    return jsonify(forecast)


@app.route("/api/sales/<sale_id>", methods=["DELETE"])
@app.route("/api/sales/<sale_id>/cancel", methods=["POST"])
def delete_sale_route(sale_id):
    denied = enforce_permission("sale:cancel", "SALE_CANCEL")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    data = request.get_json(silent=True) or {}
    restore_stock_raw = data.get("restore_stock", request.args.get("restore_stock", "true"))
    restore_stock = str(restore_stock_raw).lower() != "false" if not isinstance(restore_stock_raw, bool) else restore_stock_raw
    cancel_reason = (data.get("cancel_reason") or data.get("reason") or request.args.get("cancel_reason") or request.args.get("reason") or "").strip()
    cancel_note = (data.get("cancel_note") or data.get("note") or request.args.get("cancel_note") or "").strip()

    ok_r, msg_r, clean_reason, clean_note = validate_cancel_reason(cancel_reason, cancel_note)
    if not ok_r:
        return jsonify({"ok": False, "message": msg_r}), 400

    # Kapanan gün kilidi: satışın ait olduğu gün kapalıysa iptal edilemez
    if not str(sale_id).strip().startswith("farm_"):
        try:
            with cloud_db.db.get_connection() as conn:
                s_dt_row = conn.execute("SELECT sold_at FROM sales WHERE id = ?", (int(sale_id),)).fetchone()
            if s_dt_row and s_dt_row["sold_at"]:
                s_bdate = str(s_dt_row["sold_at"]).strip()[:10]
                if cloud_db.is_cash_day_closed(business_date=s_bdate, user_id=user_id):
                    return jsonify({
                        "ok": False,
                        "day_closed": True,
                        "message": f"🔒 {s_bdate} günü kapatılmıştır! Kapanan günde satış iptal edilemez; önce Patron günü yeniden açmalıdır.",
                    }), 409
        except Exception:
            pass

    actor = get_current_actor()
    ok, msg = cloud_db.cancel_sale(
        sale_id,
        cancel_reason=clean_reason,
        cancel_note=clean_note,
        user_id=user_id,
        restore_stock=restore_stock,
        actor=actor,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/sales/<sale_id>/datetime", methods=["POST", "PUT"])
def update_sale_datetime_route(sale_id):
    denied = enforce_permission("sale:edit", "SALE_DATETIME_UPDATE")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    data = request.json or {}
    new_dt = data.get("sold_at") or data.get("datetime") or data.get("date")
    if not new_dt:
        return jsonify({"ok": False, "message": "Geçerli bir tarih ve saat seçilmelidir!"}), 400

    # Kapanan gün kilidi
    new_bdate = str(new_dt).strip()[:10]
    if cloud_db.is_cash_day_closed(business_date=new_bdate, user_id=user_id):
        return jsonify({"ok": False, "day_closed": True, "message": f"🔒 {new_bdate} günü kapatılmıştır! Düzenleme için Patron günü yeniden açmalıdır."}), 409
    if not str(sale_id).strip().startswith("farm_"):
        try:
            with cloud_db.db.get_connection() as conn:
                s_dt_row = conn.execute("SELECT sold_at FROM sales WHERE id = ?", (int(sale_id),)).fetchone()
            if s_dt_row and s_dt_row["sold_at"]:
                old_bdate = str(s_dt_row["sold_at"]).strip()[:10]
                if cloud_db.is_cash_day_closed(business_date=old_bdate, user_id=user_id):
                    return jsonify({"ok": False, "day_closed": True, "message": f"🔒 {old_bdate} günü kapatılmıştır! Düzenleme için Patron günü yeniden açmalıdır."}), 409
        except Exception:
            pass

    actor = get_current_actor()
    ok, msg = cloud_db.update_sale_datetime(sale_id, str(new_dt), user_id=user_id, actor=actor)
    if ok:
        notify_data_change(user_id)
        raw = str(new_dt).strip().replace("T", " ")
        if len(raw) == 10:
            formatted_dt = f"{raw} 12:00:00"
        elif len(raw) == 16:
            formatted_dt = f"{raw}:00"
        elif len(raw) >= 19:
            formatted_dt = raw[:19]
        else:
            formatted_dt = raw
        return jsonify({"ok": True, "message": msg, "sold_at": formatted_dt})
    return jsonify({"ok": False, "message": msg}), 400


@app.route("/api/sales/bulk-delete", methods=["POST"])
@app.route("/api/sales/bulk-cancel", methods=["POST"])
def bulk_delete_sales_route():
    denied = enforce_permission("sale:cancel", "SALE_BULK_CANCEL")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    data = request.json or {}
    sale_ids = data.get("sale_ids", [])
    restore_stock = bool(data.get("restore_stock", True))
    cancel_reason = (data.get("cancel_reason") or data.get("reason") or "").strip()
    cancel_note = (data.get("cancel_note") or data.get("note") or "").strip()

    if not sale_ids:
        return jsonify({"ok": False, "message": "İptal edilecek satış seçilmedi!"}), 400

    ok_r, msg_r, clean_reason, clean_note = validate_cancel_reason(cancel_reason, cancel_note)
    if not ok_r:
        return jsonify({"ok": False, "message": msg_r}), 400

    # Kapanan gün kilidi: seçilen satışlardan biri kapalı güne aitse engelle
    for sid in sale_ids:
        if not str(sid).strip().startswith("farm_"):
            try:
                with cloud_db.db.get_connection() as conn:
                    s_dt_row = conn.execute("SELECT sold_at FROM sales WHERE id = ?", (int(sid),)).fetchone()
                if s_dt_row and s_dt_row["sold_at"]:
                    s_bdate = str(s_dt_row["sold_at"]).strip()[:10]
                    if cloud_db.is_cash_day_closed(business_date=s_bdate, user_id=user_id):
                        return jsonify({
                            "ok": False,
                            "day_closed": True,
                            "message": f"🔒 {s_bdate} günü kapatılmıştır! Kapanan günde satış iptal edilemez; önce Patron günü yeniden açmalıdır.",
                        }), 409
            except Exception:
                pass

    actor = get_current_actor()
    ok, msg, count = cloud_db.delete_sales_bulk(
        sale_ids,
        user_id=user_id,
        restore_stock=restore_stock,
        cancel_reason=clean_reason,
        cancel_note=clean_note,
        actor=actor,
        require_reason=True,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg, "count": count}), (200 if ok else 400)


@app.route("/api/sales/history", methods=["GET"])
def get_sales_history():
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "sales": []}), 401
    actor = get_current_actor()
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    customer_name = request.args.get("customer_name")

    # Çalışan sadece bugünün satışlarını görebilir; geçmiş gün sorgusu engellenir ve loglanır
    if not has_permission(actor["role"], "sale:view_history"):
        today_str = get_turkey_now_str("%Y-%m-%d")
        if (start_date and start_date.strip() != today_str) or (end_date and end_date.strip() != today_str):
            log_unauthorized_attempt(
                action="PAST_SALES_HISTORY_ACCESS",
                resource="GET /api/sales/history",
                actor=actor,
                user_id=user_id,
                ip_address=actor.get("ip_address"),
                details={"start_date": start_date, "end_date": end_date, "today": today_str},
                db=cloud_db.db,
            )
            return jsonify({
                "ok": False,
                "forbidden": True,
                "message": "🚫 Çalışan sadece bugünün satışlarını görüntüleyebilir. Geçmiş günler için Patron yetkisi gerekir.",
                "sales": [],
            }), 403
        start_date = today_str
        end_date = today_str

    include_archive = str(request.args.get("include_archive") or "").strip().lower() in ("1", "true", "yes")
    history = cloud_db.get_sales_history(
        user_id=user_id,
        start_date=start_date,
        end_date=end_date,
        customer_name=customer_name,
        include_archive=include_archive,
    )
    return jsonify({"ok": True, "sales": history, "role": actor["role"]})


@app.route("/api/sales/analytics", methods=["GET"])
def get_sales_analytics():
    denied = enforce_permission("report:view", "SALES_ANALYTICS_VIEW")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    include_archive = str(request.args.get("include_archive") or "").strip().lower() in ("1", "true", "yes")
    analytics = cloud_db.get_sales_analytics(
        user_id=user_id,
        start_date=start_date,
        end_date=end_date,
        include_archive=include_archive,
    )
    hours = cloud_db.get_store_hours(user_id=user_id)
    return jsonify({"ok": True, "analytics": analytics, "store_hours": hours})


@app.route("/api/expenses", methods=["GET", "POST"])
def handle_expenses():
    perm = "expense:create" if request.method == "POST" else "expense:view"
    denied = enforce_permission(perm, "EXPENSE_ACCESS")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "expenses": []}), 401
    if request.method == "POST":
        data = request.json or {}
        title = data.get("title", "")
        raw_amount = data.get("amount", 0)
        confirm_high_amount = bool(data.get("confirm_high_amount", False))
        val_check = validate_monetary_amount(
            raw_amount,
            field_label="Gider tutarı",
            allow_zero=False,
            confirm_high_amount=confirm_high_amount,
        )
        if not val_check["ok"]:
            status_code = 409 if val_check["requires_confirmation"] else 400
            return jsonify({
                "ok": False,
                "message": val_check["message"],
                "requires_confirmation": val_check["requires_confirmation"],
                "amount": val_check["value"],
                "warning_threshold": val_check["warning_threshold"],
            }), status_code

        amount = val_check["value"]
        category = data.get("category", "Fatura")
        payment_method = data.get("payment_method", "nakit")
        expense_date = data.get("expense_date") or get_turkey_now_str("%Y-%m-%d")
        note = data.get("note", "")
        actor = get_current_actor()

        if cloud_db.is_cash_day_closed(business_date=str(expense_date)[:10], user_id=user_id):
            return jsonify({
                "ok": False,
                "day_closed": True,
                "message": f"🔒 {str(expense_date)[:10]} günü kapatılmıştır! Kapanan güne gider eklenemez.",
            }), 409

        ok, msg, exp = cloud_db.add_expense(
            title=title,
            amount=amount,
            category=category,
            expense_date=expense_date,
            note=note,
            user_id=user_id,
            actor=actor,
            payment_method=payment_method,
        )
        if ok:
            notify_data_change(user_id)
            try:
                exp_id = exp.get("id") if isinstance(exp, dict) else int(time.time() * 1000)
                pm_lbl = "POS / Kart" if str(payment_method or "nakit").strip().lower() in ("kart", "pos") else "Nakit"
                exp_title_txt = str(title or "").strip() or str(category or "Gider")
                note_part = f"\nNot: {str(note).strip()}" if str(note or "").strip() else ""
                _exp_kwargs = {
                    "title": f"🧾 Yeni Gider — {amount:.2f} ₺",
                    "body": f"{exp_title_txt} ({category} / {pm_lbl})\nKaydeden: {actor.get('name', 'Kullanıcı')}{note_part}",
                    "url": "/",
                    "tag": f"expense-added-{exp_id}",
                    "user_id": user_id,
                    "event_id": f"expense:{user_id}:{exp_id}",
                }
                if is_real_push_allowed():
                    threading.Thread(target=send_push_to_all, kwargs=_exp_kwargs, daemon=True).start()
                else:
                    send_push_to_all(**_exp_kwargs)
            except Exception as _e_push:
                logger.debug(f"Gider bildirimi gönderim uyarısı: {_e_push}")
        return jsonify({"ok": ok, "message": msg, "expense": exp}), (200 if ok else 400)

    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    expenses = cloud_db.get_expenses(user_id=user_id, start_date=start_date, end_date=end_date)
    return jsonify({"ok": True, "expenses": expenses})


@app.route("/api/expenses/<int:expense_id>", methods=["DELETE"])
@app.route("/api/expenses/<int:expense_id>/cancel", methods=["POST"])
def cancel_expense_route(expense_id: int):
    denied = enforce_permission("expense:cancel", "EXPENSE_CANCEL")
    if denied:
        return denied
    user_id = get_current_user_id()
    with cloud_db.db.get_connection() as conn:
        e_row = conn.execute("SELECT expense_date FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if e_row and e_row["expense_date"] and cloud_db.is_cash_day_closed(business_date=str(e_row["expense_date"])[:10], user_id=user_id):
        return jsonify({"ok": False, "day_closed": True, "message": "🔒 Kapanan güne ait gider iptal edilemez!"}), 409

    data = request.get_json(silent=True) or {}
    cancel_reason = (data.get("cancel_reason") or data.get("reason") or request.args.get("cancel_reason") or "").strip()
    cancel_note = (data.get("cancel_note") or data.get("note") or request.args.get("cancel_note") or "").strip()
    actor = get_current_actor()

    ok, msg = cloud_db.cancel_expense(
        expense_id,
        cancel_reason=cancel_reason,
        cancel_note=cancel_note,
        user_id=user_id,
        actor=actor,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/cash-day/status", methods=["GET"])
def get_cash_day_status():
    user_id = get_current_user_id()
    actor = get_current_actor()
    today_str = get_turkey_now_str("%Y-%m-%d")
    req_date = (request.args.get("date") or today_str).strip()[:10]
    if req_date != today_str and not has_permission(actor["role"], "cash:view"):
        log_unauthorized_attempt(
            action="PAST_CASH_DAY_ACCESS",
            resource="GET /api/cash-day/status",
            actor=actor,
            user_id=user_id,
            ip_address=actor.get("ip_address"),
            details={"requested_date": req_date},
            db=cloud_db.db,
        )
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Geçmiş gün kasa bilgisi için Patron yetkisi gerekir."}), 403
    day = cloud_db.get_cash_day(business_date=req_date, user_id=user_id)
    carryover = cloud_db.get_previous_cash_carryover(business_date=req_date, user_id=user_id)
    midday = cloud_db.build_midday_status(day, blind_mode=(actor["role"] != "patron"))
    return jsonify({
        "ok": True,
        "business_date": req_date,
        "is_open": bool(day and day.get("status") == "open"),
        "day": day,
        "midday": midday,
        "carryover": carryover,
    })


@app.route("/api/cash-day/open", methods=["POST"])
def open_cash_day_route():
    denied = enforce_permission("cash_day:open", "CASH_DAY_OPEN")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.json or {}
    today_str = get_turkey_now_str("%Y-%m-%d")
    b_date = str(data.get("business_date") or today_str).strip()[:10]

    if b_date != today_str and not has_permission(actor["role"], "day:reopen"):
        log_unauthorized_attempt(
            action="PAST_CASH_DAY_OPEN",
            resource="POST /api/cash-day/open",
            actor=actor,
            user_id=user_id,
            ip_address=actor.get("ip_address"),
            details={"requested_date": b_date},
            db=cloud_db.db,
        )
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Çalışan sadece bugünün gün açılışını yapabilir."}), 403

    confirm_high = bool(data.get("confirm_high_amount", False))
    val_check = validate_monetary_amount(
        data.get("opening_amount", 0),
        field_label="Açılış kasası",
        allow_zero=True,
        confirm_high_amount=confirm_high,
    )
    if not val_check["ok"]:
        code = 409 if val_check["requires_confirmation"] else 400
        return jsonify({
            "ok": False,
            "message": val_check["message"],
            "requires_confirmation": val_check["requires_confirmation"],
            "amount": val_check["value"],
        }), code

    ok, msg, day_rec = cloud_db.open_cash_day(
        opening_amount=val_check["value"],
        business_date=b_date,
        opening_note=str(data.get("opening_note") or data.get("note") or "").strip(),
        check_carryover=bool(data.get("check_carryover", False)),
        confirm_mismatch=bool(data.get("confirm_mismatch", False)),
        user_id=user_id,
        actor=actor,
    )
    if not ok and isinstance(day_rec, dict) and day_rec.get("carryover_mismatch"):
        return jsonify({
            "ok": False,
            "carryover_mismatch": True,
            "message": msg,
            "previous_date": day_rec.get("previous_date"),
        }), 409

    if ok:
        notify_data_change(user_id)
        if isinstance(day_rec, dict) and day_rec.get("morning_mismatch"):
            mm = day_rec["morning_mismatch"]
            try:
                _mm_kwargs = {
                    "title": "🚨 Sabah Kasa Devir Uyuşmazlığı!",
                    "body": f"Önceki akşam kasada {mm['expected_morning_cash']:.2f} ₺ bırakıldı, sabah {mm['entered_amount']:.2f} ₺ girildi (Fark: {mm['diff']:+.2f} ₺).",
                    "url": "/",
                    "tag": f"morning-mismatch-{b_date}",
                    "user_id": user_id,
                    "event_id": f"morning_mismatch:{user_id}:{b_date}:{mm['entered_amount']}",
                    "coalesce_key": f"morning_mismatch:{user_id}:{b_date}",
                    "coalesce_window_sec": 300,
                }
                if is_real_push_allowed():
                    threading.Thread(target=send_push_to_all, kwargs=_mm_kwargs, daemon=True).start()
                else:
                    send_push_to_all(**_mm_kwargs)
            except Exception:
                pass
    return jsonify({"ok": ok, "message": msg, "day": day_rec}), (200 if ok else 400)


@app.route("/api/cash-day/update-values", methods=["POST"])
def update_cash_day_values_route():
    """Sabah kasa, akşam kasa, POS toplamı ve gün içi giderleri kaydeder; tüm tutar değişikliklerini saat + eski/yeni değer ile loglar."""
    denied = enforce_permission("cash_day:open", "CASH_DAY_UPDATE_VALUES")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.json or {}
    today_str = get_turkey_now_str("%Y-%m-%d")
    b_date = str(data.get("business_date") or data.get("date") or today_str).strip()[:10]

    if b_date != today_str and not has_permission(actor["role"], "day:reopen"):
        log_unauthorized_attempt(
            action="PAST_CASH_DAY_UPDATE",
            resource="POST /api/cash-day/update-values",
            actor=actor,
            user_id=user_id,
            ip_address=actor.get("ip_address"),
            details={"requested_date": b_date},
            db=cloud_db.db,
        )
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Çalışan sadece bugünün kasa değerlerini güncelleyebilir."}), 403

    confirm_high = bool(data.get("confirm_high_amount", False))
    parsed: Dict[str, Optional[float]] = {"opening_amount": None, "counted_cash": None, "entered_pos_total": None}
    labels = {
        "opening_amount": "Sabah kasa",
        "counted_cash": "Akşam kasa",
        "entered_pos_total": "POS toplamı",
    }
    for key, label in labels.items():
        raw = data.get(key)
        if raw is not None and str(raw).strip() != "":
            chk = validate_monetary_amount(raw, field_label=label, allow_zero=True, confirm_high_amount=confirm_high)
            if not chk["ok"]:
                return jsonify({
                    "ok": False,
                    "message": chk["message"],
                    "requires_confirmation": chk["requires_confirmation"],
                }), (409 if chk["requires_confirmation"] else 400)
            parsed[key] = chk["value"]

    for exp_item in (data.get("new_expenses") or []):
        exp_chk = validate_monetary_amount(
            exp_item.get("amount"),
            field_label="Gider tutarı",
            allow_zero=False,
            confirm_high_amount=confirm_high,
        )
        if not exp_chk["ok"]:
            return jsonify({
                "ok": False,
                "message": exp_chk["message"],
                "requires_confirmation": exp_chk["requires_confirmation"],
            }), (409 if exp_chk["requires_confirmation"] else 400)

    ok, msg, summary = cloud_db.update_cash_day_values(
        business_date=b_date,
        opening_amount=parsed["opening_amount"],
        counted_cash=parsed["counted_cash"],
        entered_pos_total=parsed["entered_pos_total"],
        new_expenses=data.get("new_expenses") or [],
        reason=str(data.get("reason") or "").strip(),
        user_id=user_id,
        actor=actor,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg, "summary": summary}), (200 if ok else 400)


@app.route("/api/cash-day/history", methods=["GET"])
def get_cash_day_history_route():
    """Sabah kasa / akşam kasa / POS değişiklik geçmişini (saat kaçta kaç yazıldı -> sonra kaç yazıldı) döner."""
    user_id = get_current_user_id()
    actor = get_current_actor()
    today_str = get_turkey_now_str("%Y-%m-%d")
    req_date = (request.args.get("date") or today_str).strip()[:10]
    if req_date != today_str and not has_permission(actor["role"], "cash:view"):
        log_unauthorized_attempt(
            action="PAST_CASH_HISTORY_ACCESS",
            resource="GET /api/cash-day/history",
            actor=actor,
            user_id=user_id,
            ip_address=actor.get("ip_address"),
            details={"requested_date": req_date},
            db=cloud_db.db,
        )
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Geçmiş gün kasa değişiklik geçmişi için Patron yetkisi gerekir."}), 403

    history = cloud_db.get_cash_day_value_history(business_date=req_date, user_id=user_id)
    return jsonify({"ok": True, "business_date": req_date, "history": history})


@app.route("/api/cash-day/summary", methods=["GET"])
def get_cash_day_summary_route():
    user_id = get_current_user_id()
    actor = get_current_actor()
    today_str = get_turkey_now_str("%Y-%m-%d")
    req_date = (request.args.get("date") or today_str).strip()[:10]
    if req_date != today_str and not has_permission(actor["role"], "cash:view"):
        log_unauthorized_attempt(
            action="PAST_CASH_SUMMARY_ACCESS",
            resource="GET /api/cash-day/summary",
            actor=actor,
            user_id=user_id,
            ip_address=actor.get("ip_address"),
            details={"requested_date": req_date},
            db=cloud_db.db,
        )
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Geçmiş gün kasa özetini sadece Patron görüntüleyebilir."}), 403

    summary = cloud_db.get_cash_summary(business_date=req_date, user_id=user_id)
    if actor["role"] != "patron" and isinstance(summary, dict):
        summary["midday"] = cloud_db.build_midday_status(summary.get("day"), blind_mode=True)
        summary["upper_drawer_alert"] = cloud_db.build_upper_drawer_alert(
            summary.get("day"),
            current_upper_cash=float(summary.get("expected_cash") or 0.0),
            limit_tl=float(summary.get("upper_drawer_limit") or 600.0),
            blind_mode=True,
        )
    return jsonify({"ok": True, "summary": summary, "role": actor["role"]})


@app.route("/api/cash-movements", methods=["GET", "POST"])
def handle_cash_movements():
    user_id = get_current_user_id()
    actor = get_current_actor()

    if request.method == "POST":
        data = request.json or {}
        movement_type = str(data.get("movement_type", "tahsilat")).strip().lower()
        category = str(data.get("category", "genel")).strip().lower() or "genel"

        # Rol yetki kontrolü: Patron çekimi ve nakit çıkış sadece Patron'a, nakit giriş (para üstü vb.) Çalışan'a da açık
        if str(data.get("source") or "").strip().lower() == "lower" and category == "patron_cekis":
            category = "patron_alt_cekmece"
        if category in ("patron_cekis", "patron_alt_cekmece"):
            denied = enforce_permission("cash:patron_withdraw", "PATRON_CASH_WITHDRAW")
            if denied:
                return denied
            movement_type = "kasa_cikis"
        elif movement_type == "kasa_giris":
            denied = enforce_permission("cash:in", "CASH_IN_CREATE")
            if denied:
                return denied
        else:
            denied = enforce_permission("cash:create", "CASH_MOVEMENT_CREATE")
            if denied:
                return denied

        description = data.get("description", "")
        confirm_short_desc = bool(data.get("confirm_short_description", False))
        desc_check = validate_cash_description(
            description,
            movement_type,
            confirm_short_description=confirm_short_desc,
        )
        if not desc_check["ok"]:
            status_code = 409 if desc_check["requires_confirmation"] else 400
            return jsonify({
                "ok": False,
                "message": desc_check["message"],
                "requires_confirmation": desc_check["requires_confirmation"],
                "warning_type": desc_check.get("warning_type"),
            }), status_code

        customer_name = data.get("customer_name")
        movement_date = data.get("movement_date")
        note = data.get("note", "")
        confirm_high_amount = bool(data.get("confirm_high_amount", False))

        mov_bdate = str(movement_date).strip()[:10] if (movement_date and str(movement_date).strip()) else get_turkey_now_str("%Y-%m-%d")
        if cloud_db.is_cash_day_closed(business_date=mov_bdate, user_id=user_id):
            return jsonify({
                "ok": False,
                "day_closed": True,
                "message": f"🔒 {mov_bdate} günü kapatılmıştır! Kapanan güne kasa hareketi eklenemez.",
            }), 409

        val_check = validate_monetary_amount(
            data.get("amount", 0),
            field_label="İşlem tutarı",
            allow_zero=False,
            confirm_high_amount=confirm_high_amount,
        )
        if not val_check["ok"]:
            status_code = 409 if val_check["requires_confirmation"] else 400
            return jsonify({
                "ok": False,
                "message": val_check["message"],
                "requires_confirmation": val_check["requires_confirmation"],
                "amount": val_check["value"],
                "warning_threshold": val_check["warning_threshold"],
            }), status_code

        ok, msg, rec = cloud_db.add_cash_movement(
            movement_type=movement_type,
            amount=val_check["value"],
            description=desc_check["value"],
            category=category,
            customer_name=customer_name,
            movement_date=movement_date,
            note=note,
            user_id=user_id,
            actor=actor,
        )
        if ok:
            notify_data_change(user_id)
            if category == "patron_cekis":
                try:
                    mov_id = rec.get("id") if isinstance(rec, dict) else int(time.time() * 1000)
                    _pw_kwargs = {
                        "title": f"💸 Patron Nakit Aldı — {val_check['value']:.2f} ₺",
                        "body": f"Kasadan {val_check['value']:.2f} ₺ patron nakit çıkışı yapıldı.\nKaydeden: {actor.get('name', 'Kullanıcı')}\nAçıklama: {desc_check['value']}",
                        "url": "/",
                        "tag": f"patron-withdraw-{mov_id}",
                        "user_id": user_id,
                        "event_id": f"patron_withdraw:{user_id}:{mov_id}",
                    }
                    if is_real_push_allowed():
                        threading.Thread(target=send_push_to_all, kwargs=_pw_kwargs, daemon=True).start()
                    else:
                        send_push_to_all(**_pw_kwargs)
                except Exception as _e_pw:
                    logger.debug(f"Patron nakit çekim bildirimi uyarısı: {_e_pw}")
        return jsonify({"ok": ok, "message": msg, "movement": rec}), (200 if ok else 400)

    # GET
    denied = enforce_permission("cash:view", "CASH_MOVEMENT_VIEW")
    if denied:
        return denied
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    m_type = request.args.get("movement_type")
    res = cloud_db.get_cash_movements(
        user_id=user_id,
        start_date=start_date,
        end_date=end_date,
        movement_type=m_type,
        include_cancelled=True,
    )
    return jsonify({"ok": True, **res})


@app.route("/api/cash-movements/<int:movement_id>", methods=["PUT"])
def update_patron_withdrawal_route(movement_id: int):
    denied = enforce_permission("cash:patron_withdraw", "PATRON_CASH_WITHDRAW_EDIT")
    if denied:
        return denied
    data = request.get_json(silent=True) or {}
    amount = validate_monetary_amount(
        data.get("amount"), field_label="Nakit alımı", allow_zero=False,
        confirm_high_amount=data.get("confirm_high_amount") is True,
    )
    if not amount["ok"]:
        return jsonify(ok=False, message=amount["message"], requires_confirmation=amount["requires_confirmation"]), 400
    uid = get_current_user_id()
    ok, msg = cloud_db.update_patron_withdrawal(
        movement_id, amount=amount["value"], description=str(data.get("description") or "")[:500],
        reason=str(data.get("reason") or "")[:500], user_id=uid, actor=get_current_actor(),
    )
    if ok:
        notify_data_change(uid)
    return jsonify(ok=ok, message=msg), (200 if ok else 400)


@app.route("/api/cash-movements/<int:movement_id>", methods=["DELETE"])
@app.route("/api/cash-movements/<int:movement_id>/cancel", methods=["POST"])
def cancel_cash_movement_route(movement_id: int):
    denied = enforce_permission("cash:cancel", "CASH_MOVEMENT_CANCEL")
    if denied:
        return denied
    user_id = get_current_user_id()
    with cloud_db.db.get_connection() as conn:
        m_row = conn.execute("SELECT movement_date FROM cash_movements WHERE id = ?", (movement_id,)).fetchone()
    if m_row and m_row["movement_date"] and cloud_db.is_cash_day_closed(business_date=str(m_row["movement_date"])[:10], user_id=user_id):
        return jsonify({"ok": False, "day_closed": True, "message": "🔒 Kapanan güne ait kasa hareketi iptal edilemez!"}), 409

    data = request.get_json(silent=True) or {}
    cancel_reason = (data.get("cancel_reason") or data.get("reason") or request.args.get("cancel_reason") or "").strip()
    cancel_note = (data.get("cancel_note") or data.get("note") or request.args.get("cancel_note") or "").strip()
    actor = get_current_actor()

    ok, msg = cloud_db.cancel_cash_movement(
        movement_id,
        cancel_reason=cancel_reason,
        cancel_note=cancel_note,
        user_id=user_id,
        actor=actor,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/reports/cancelled", methods=["GET"])
def get_cancelled_report_route():
    """Patron için iptal edilen satış/gider/tahsilat/kasa/çiftlik kayıtları raporu."""
    denied = enforce_permission("cancelled_report:view", "CANCELLED_REPORT_VIEW")
    if denied:
        return denied
    user_id = get_current_user_id()
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    entity_type = request.args.get("entity_type")
    report = cloud_db.get_cancelled_report(
        user_id=user_id,
        start_date=start_date,
        end_date=end_date,
        entity_type=entity_type,
    )
    return jsonify({"ok": True, "report": report})


@app.route("/api/reports/discrepancies", methods=["GET"])
def get_discrepancy_report_route():
    """Sadece Patron için gün sonu fark geçmişi, çalışan bazlı toplam/aylık rapor ve 3+ gün tekrar uyarıları."""
    denied = enforce_permission("report:view", "DISCREPANCY_REPORT_VIEW")
    if denied:
        return denied
    user_id = get_current_user_id()
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    cashier_name = request.args.get("cashier_name")
    report = cloud_db.get_discrepancy_report(
        user_id=user_id,
        start_date=start_date,
        end_date=end_date,
        cashier_name=cashier_name,
    )
    return jsonify({"ok": True, "report": report})


@app.route("/api/audit-logs", methods=["GET"])
def get_audit_logs_route():
    """Patron için salt okunur denetim kayıtları (audit log) listesi."""
    denied = enforce_permission("audit:view", "AUDIT_LOGS_VIEW")
    if denied:
        return denied
    user_id = get_current_user_id()
    entity_type = request.args.get("entity_type")
    action = request.args.get("action")
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    limit = request.args.get("limit", default=200, type=int)
    logs = get_audit_logs(
        user_id=user_id,
        entity_type=entity_type,
        action=action,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        db=cloud_db.db,
    )
    return jsonify({"ok": True, "logs": logs})


@app.route("/api/cash-day/reconciliation", methods=["GET", "POST"])
def cash_day_reconciliation_route():
    """Gün sonu mutabakat önizlemesi: Sistem | Girilen | Fark karşılaştırması."""
    user_id = get_current_user_id()
    actor = get_current_actor()
    today_str = get_turkey_now_str("%Y-%m-%d")

    if request.method == "POST":
        data = request.json or {}
        req_date = str(data.get("business_date") or data.get("date") or today_str).strip()[:10]
        opening_amount_raw = data.get("opening_amount")
        counted_cash = data.get("counted_cash")
        entered_pos_total = data.get("entered_pos_total")
        entered_expenses_total = data.get("entered_expenses_total")
        pending_expenses = data.get("new_expenses") or data.get("pending_expenses") or []
    else:
        req_date = (request.args.get("date") or today_str).strip()[:10]
        opening_amount_raw = request.args.get("opening_amount", type=float)
        counted_cash = request.args.get("counted_cash", type=float)
        entered_pos_total = request.args.get("entered_pos_total", type=float)
        entered_expenses_total = request.args.get("entered_expenses_total", type=float)
        pending_expenses = []

    if req_date != today_str and not has_permission(actor["role"], "cash:view"):
        log_unauthorized_attempt(
            action="PAST_DAY_RECONCILIATION_ACCESS",
            resource=f"{request.method} /api/cash-day/reconciliation",
            actor=actor,
            user_id=user_id,
            ip_address=actor.get("ip_address"),
            details={"requested_date": req_date},
            db=cloud_db.db,
        )
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Geçmiş gün mutabakatını sadece Patron görüntüleyebilir."}), 403

    try:
        o_amt = float(opening_amount_raw) if opening_amount_raw is not None and str(opening_amount_raw).strip() != "" else None
        c_cash = float(counted_cash) if counted_cash is not None and str(counted_cash).strip() != "" else None
        e_pos = float(entered_pos_total) if entered_pos_total is not None and str(entered_pos_total).strip() != "" else None
        e_exp = float(entered_expenses_total) if entered_expenses_total is not None and str(entered_expenses_total).strip() != "" else None
    except (ValueError, TypeError):
        return jsonify({"ok": False, "message": "Geçersiz sayısal mutabakat girişi!"}), 400

    summary = cloud_db.get_cash_summary(
        business_date=req_date,
        user_id=user_id,
        counted_cash=c_cash,
        entered_pos_total=e_pos,
        entered_expenses_total=e_exp,
        pending_expenses=pending_expenses,
        opening_amount_override=o_amt,
    )
    return jsonify({"ok": True, "reconciliation": summary, "role": actor["role"]})


@app.route("/api/cash-day/check-blind", methods=["POST"])
def check_blind_cash_day_route():
    """Çalışana beklenen ciroyu göstermeden sayılan nakit ve POS'ta açık/fazlalık var mı kontrol eder; fark varsa Patron'a anında bildirim gönderir."""
    denied = enforce_permission("cash_day:close", "CASH_DAY_BLIND_CHECK")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.json or {}
    today_str = get_turkey_now_str("%Y-%m-%d")
    b_date = str(data.get("business_date") or today_str).strip()[:10]

    try:
        c_cash = float(data.get("counted_cash"))
        e_pos = float(data.get("entered_pos_total", 0))
    except (ValueError, TypeError):
        return jsonify({"ok": False, "message": "Lütfen kasadaki toplam nakit ve POS tutarını sayısal olarak giriniz!"}), 400

    if c_cash < 0 or e_pos < 0:
        return jsonify({"ok": False, "message": "Tutarlar negatif olamaz!"}), 400

    summary = cloud_db.get_cash_summary(
        business_date=b_date,
        user_id=user_id,
        counted_cash=c_cash,
        entered_pos_total=e_pos,
    )
    cash_cmp = summary["comparison"]["cash"]
    pos_cmp = summary["comparison"]["pos"]
    has_diff = bool(summary["has_difference"])

    warnings = []
    if cash_cmp["status"] == "shortage":
        warnings.append(f"Nakit kasada {abs(float(cash_cmp['diff'])):.2f} ₺ AÇIK (eksik) var")
    elif cash_cmp["status"] == "surplus":
        warnings.append(f"Nakit kasada +{float(cash_cmp['diff']):.2f} ₺ FAZLALIK var")
    if pos_cmp["status"] == "shortage":
        warnings.append(f"POS toplamında {abs(float(pos_cmp['diff'])):.2f} ₺ AÇIK (eksik) var")
    elif pos_cmp["status"] == "surplus":
        warnings.append(f"POS toplamında +{float(pos_cmp['diff']):.2f} ₺ FAZLALIK var")

    insist = bool(data.get("insist", False))
    if has_diff:
        if insist:
            emp_msg = "📲 Girdiğiniz değerler patrona bildirilerek yollanıyor. Lütfen bozuk para ve bütün parayı ayırınız!"
        else:
            emp_msg = f"⚠️ Girdiğiniz değerlerde fark tespit edildi: {', '.join(warnings)}. Lütfen tekrar kontrol sağlayınız!"
        try:
            c_diff = float(cash_cmp["diff"])
            p_diff = float(pos_cmp["diff"])
            diff_parts = []
            if abs(c_diff) >= 0.01:
                diff_parts.append(f"{c_diff:+.2f} ₺ ({'Nakit eksik' if c_diff < 0 else 'Sistem eksik / Kasada fazla'})")
            if abs(p_diff) >= 0.01:
                diff_parts.append(f"POS {p_diff:+.2f} ₺ ({'POS eksik' if p_diff < 0 else 'Sistem eksik / POS fazla'})")
            _chk_kwargs = {
                "title": "🚨 Gün Sonu Sayımda Fark Uyarısı!" if not insist else "🚨 Çalışan Farklı Sayımı Onayladı!",
                "body": f"{actor['name']}: Sistem ile girilen tutar arasında {', '.join(diff_parts)} fark var (Girilen Nakit: {c_cash:.2f} ₺, POS: {e_pos:.2f} ₺).",
                "url": "/",
                "tag": f"day-check-diff-{b_date}",
                "user_id": user_id,
                "event_id": f"day_check_diff:{user_id}:{b_date}:{'insist' if insist else 'check'}:{c_cash}:{e_pos}",
                "coalesce_key": f"day_check_diff:{user_id}:{b_date}",
                "coalesce_window_sec": 60,
            }
            if is_real_push_allowed():
                threading.Thread(target=send_push_to_all, kwargs=_chk_kwargs, daemon=True).start()
            else:
                send_push_to_all(**_chk_kwargs)
        except Exception:
            pass
    else:
        emp_msg = "✅ Girdiğiniz nakit ve POS değerleri tam tutuyor! Lütfen bütün parayı ve bozuk parayı ayırınız."

    return jsonify({
        "ok": True,
        "has_difference": has_diff,
        "insisted": insist,
        "cash_status": cash_cmp["status"],
        "cash_diff": cash_cmp["diff"],
        "pos_status": pos_cmp["status"],
        "pos_diff": pos_cmp["diff"],
        "employee_message": emp_msg,
    })


@app.route("/api/cash-day/close", methods=["POST"])
def close_cash_day_route():
    """Gün sonu kapanışını, üst/alt çekmece nakit ayrımını onaylar ve Patron'a günlük ciro + fark bildirimi yollar."""
    denied = enforce_permission("cash_day:close", "CASH_DAY_CLOSE")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.json or {}
    today_str = get_turkey_now_str("%Y-%m-%d")
    b_date = str(data.get("business_date") or data.get("date") or today_str).strip()[:10]

    if b_date != today_str and not has_permission(actor["role"], "day:reopen"):
        log_unauthorized_attempt(
            action="PAST_CASH_DAY_CLOSE",
            resource="POST /api/cash-day/close",
            actor=actor,
            user_id=user_id,
            ip_address=actor.get("ip_address"),
            details={"requested_date": b_date},
            db=cloud_db.db,
        )
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Çalışan sadece bugünün kapanışını yapabilir."}), 403

    confirm_high = bool(data.get("confirm_high_amount", False))
    cash_val = validate_monetary_amount(
        data.get("counted_cash"),
        field_label="Sayılan nakit",
        allow_zero=True,
        confirm_high_amount=confirm_high,
    )
    if not cash_val["ok"]:
        return jsonify({
            "ok": False,
            "message": cash_val["message"],
            "requires_confirmation": cash_val["requires_confirmation"],
        }), (409 if cash_val["requires_confirmation"] else 400)

    pos_val = validate_monetary_amount(
        data.get("entered_pos_total", 0),
        field_label="POS toplamı",
        allow_zero=True,
        confirm_high_amount=confirm_high,
    )
    if not pos_val["ok"]:
        return jsonify({
            "ok": False,
            "message": pos_val["message"],
            "requires_confirmation": pos_val["requires_confirmation"],
        }), (409 if pos_val["requires_confirmation"] else 400)

    ent_exp = data.get("entered_expenses_total")
    ent_exp_val = None
    if ent_exp is not None and str(ent_exp).strip() != "":
        exp_chk = validate_monetary_amount(
            ent_exp,
            field_label="Girilen gider toplamı",
            allow_zero=True,
            confirm_high_amount=confirm_high,
        )
        if not exp_chk["ok"]:
            return jsonify({
                "ok": False,
                "message": exp_chk["message"],
                "requires_confirmation": exp_chk["requires_confirmation"],
            }), (409 if exp_chk["requires_confirmation"] else 400)
        ent_exp_val = exp_chk["value"]

    raw_upper = data.get("upper_drawer_cash")
    upper_val = None
    if raw_upper is not None and str(raw_upper).strip() != "":
        up_chk = validate_monetary_amount(
            raw_upper,
            field_label="Üst çekmece bozuk para",
            allow_zero=True,
            confirm_high_amount=confirm_high,
        )
        if not up_chk["ok"]:
            return jsonify({
                "ok": False,
                "message": up_chk["message"],
                "requires_confirmation": up_chk["requires_confirmation"],
            }), (409 if up_chk["requires_confirmation"] else 400)
        upper_val = up_chk["value"]

    raw_lower = data.get("lower_drawer_cash")
    lower_val = None
    if raw_lower is not None and str(raw_lower).strip() != "":
        low_chk = validate_monetary_amount(
            raw_lower,
            field_label="Alt çekmece bütün para",
            allow_zero=True,
            confirm_high_amount=confirm_high,
        )
        if not low_chk["ok"]:
            return jsonify({
                "ok": False,
                "message": low_chk["message"],
                "requires_confirmation": low_chk["requires_confirmation"],
            }), (409 if low_chk["requires_confirmation"] else 400)
        lower_val = low_chk["value"]

    # Kapanışta sabah kasa da düzenlendiyse önce saatli değişiklik kaydını işle
    raw_open = data.get("opening_amount")
    if raw_open is not None and str(raw_open).strip() != "":
        open_chk = validate_monetary_amount(raw_open, field_label="Sabah kasa", allow_zero=True, confirm_high_amount=confirm_high)
        if not open_chk["ok"]:
            return jsonify({
                "ok": False,
                "message": open_chk["message"],
                "requires_confirmation": open_chk["requires_confirmation"],
            }), (409 if open_chk["requires_confirmation"] else 400)
        cloud_db.update_cash_day_values(
            business_date=b_date,
            opening_amount=open_chk["value"],
            reason=str(data.get("closing_note") or "Gün sonu sabah kasa düzeltmesi").strip(),
            user_id=user_id,
            actor=actor,
        )

    ok, msg, summary = cloud_db.close_cash_day(
        counted_cash=cash_val["value"],
        entered_pos_total=pos_val["value"],
        business_date=b_date,
        closing_note=str(data.get("closing_note") or "").strip(),
        upper_drawer_cash=upper_val,
        lower_drawer_cash=lower_val,
        confirm_insist=bool(data.get("confirm_insist", False)),
        new_expenses=data.get("new_expenses") or [],
        entered_expenses_total=ent_exp_val,
        user_id=user_id,
        actor=actor,
    )
    patron_notification = None
    if ok:
        notify_data_change(user_id)
        try:
            s = summary or {}
            day_d = s.get("day") or {}
            comp = s.get("comparison") or {}
            comp_cash = comp.get("cash") or {}
            comp_pos = comp.get("pos") or {}
            tot_rev = float(s.get("total_revenue") or 0.0)
            has_diff = bool(s.get("has_difference"))
            exp_cash = float(comp_cash.get("expected") if comp_cash.get("expected") is not None else (s.get("expected_cash") or 0.0))
            cnt_cash = float(comp_cash.get("actual") if comp_cash.get("actual") is not None else (day_d.get("counted_cash") or 0.0))
            c_diff = float(comp_cash.get("diff") or 0.0)
            exp_pos = float(comp_pos.get("expected") if comp_pos.get("expected") is not None else (s.get("expected_pos") or 0.0))
            ent_pos = float(comp_pos.get("actual") if comp_pos.get("actual") is not None else (day_d.get("entered_pos_total") or 0.0))
            p_diff = float(comp_pos.get("diff") or 0.0)
            closed_by = str(day_d.get("closed_by") or actor.get("name") or "Çalışan")

            def _tl(v: Any) -> str:
                return f"{float(v or 0.0):,.2f} ₺".replace(",", "X").replace(".", ",").replace("X", ".")

            lines = [
                f"📅 {b_date} • Kapatan: {closed_by}",
                f"Sabah Kasa: {_tl(s.get('opening_amount'))}",
                f"Nakit: {_tl(s.get('cash_sales'))} ({int(s.get('cash_sales_count') or 0)}) | POS: {_tl(s.get('pos_sales'))} ({int(s.get('pos_sales_count') or 0)})",
                f"Veresiye: {_tl(s.get('credit_sales'))} ({int(s.get('credit_sales_count') or 0)}) | İnternet: {_tl(s.get('internet_sales'))} ({int(s.get('internet_sales_count') or 0)})",
                f"TOPLAM CİRO: {_tl(tot_rev)} ({int(s.get('total_sales_count') or 0)} işlem)",
                f"Tahsilat (N/P): {_tl(s.get('credit_collections_cash'))} / {_tl(s.get('credit_collections_pos'))}",
                f"Gider: {_tl(s.get('total_expenses'))} | Patron Çekiş: {_tl(s.get('patron_withdrawals'))}",
                f"Nakit: Sist {_tl(exp_cash)} / Say {_tl(cnt_cash)} (Fark: {c_diff:+.2f} ₺)",
                f"POS: Sist {_tl(exp_pos)} / Gir {_tl(ent_pos)} (Fark: {p_diff:+.2f} ₺)",
            ]
            midday_lower = float(s.get("midday_lower_drawer_cash") or 0.0)
            if s.get("upper_drawer_cash") is not None or s.get("lower_drawer_cash") is not None:
                if midday_lower > 0.005:
                    tot_lower = float(s.get("total_lower_drawer_cash") or (midday_lower + float(s.get("lower_drawer_cash") or 0.0)))
                    lines.append(
                        f"Alt Çekmece: Öğle {_tl(midday_lower)} + Akşam {_tl(s.get('lower_drawer_cash'))} = TOPLAM {_tl(tot_lower)}"
                    )
                    lines.append(f"Üst Çekmece (Yarına Devir): {_tl(s.get('upper_drawer_cash'))}")
                else:
                    lines.append(
                        f"Alt Çekmece: {_tl(s.get('lower_drawer_cash'))} | Üst Çekmece: {_tl(s.get('upper_drawer_cash'))}"
                    )
            c_note = str(day_d.get("closing_note") or "").strip()
            if c_note:
                lines.append(f"Not: {c_note}")

            push_title = (
                f"🚨 Gün Sonu Fişi — {_tl(tot_rev)} (Fark Var)"
                if has_diff
                else f"🧾 Gün Sonu Fişi — {_tl(tot_rev)} (Tam Denk)"
            )
            push_body = "\n".join(lines)
            patron_notification = {"title": push_title, "body": push_body}
            _dc_kwargs = {
                "title": push_title,
                "body": push_body,
                "url": f"/?open=day-close-slip&date={b_date}",
                "tag": f"day-close-{b_date}",
                "user_id": user_id,
                "event_id": f"day_close:{user_id}:{b_date}:{day_d.get('closed_at') or ''}",
            }
            if is_real_push_allowed():
                threading.Thread(target=send_push_to_all, kwargs=_dc_kwargs, daemon=True).start()
            else:
                send_push_to_all(**_dc_kwargs)
        except Exception:
            pass
    return jsonify({
        "ok": ok,
        "message": msg,
        "reconciliation": summary,
        "patron_notification": patron_notification,
    }), (200 if ok else 400)


@app.route("/api/cash-day/midday/snooze", methods=["POST"])
def snooze_midday_cash_route():
    """Öğle sonu kapama uyarısını yoğunluk nedeniyle 10 dakika erteler."""
    denied = enforce_permission("cash_day:close", "MIDDAY_CLOSE_SNOOZE")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.get_json(silent=True) or {}
    today_str = get_turkey_now_str("%Y-%m-%d")
    b_date = str(data.get("business_date") or today_str).strip()[:10]
    try:
        minutes = int(data.get("minutes", 10))
    except (ValueError, TypeError):
        minutes = 10

    ok, msg, midday = cloud_db.snooze_midday_close(
        business_date=b_date,
        minutes=minutes,
        user_id=user_id,
        actor=actor,
    )
    return jsonify({"ok": ok, "message": msg, "midday": midday}), (200 if ok else 400)


@app.route("/api/cash-day/midday/check-blind", methods=["POST"])
def check_blind_midday_cash_route():
    """Öğle sonu kör kasa sayımı: çalışana beklenen tutarı göstermeden açık/fazlalık kontrolü yapar."""
    denied = enforce_permission("cash_day:close", "MIDDAY_CLOSE_BLIND_CHECK")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.get_json(silent=True) or {}
    today_str = get_turkey_now_str("%Y-%m-%d")
    b_date = str(data.get("business_date") or today_str).strip()[:10]
    if b_date != today_str and not has_permission(actor["role"], "day:reopen"):
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Çalışan sadece bugünün öğle sonunu alabilir."}), 403

    try:
        c_cash = float(data.get("counted_cash"))
    except (ValueError, TypeError):
        return jsonify({"ok": False, "message": "Lütfen kasadaki toplam nakit tutarını sayısal olarak giriniz!"}), 400
    if c_cash < 0:
        return jsonify({"ok": False, "message": "Sayılan nakit negatif olamaz!"}), 400

    raw_pos = data.get("entered_pos_total")
    e_pos: Optional[float] = None
    if raw_pos is not None and str(raw_pos).strip() != "":
        try:
            e_pos = float(raw_pos)
        except (ValueError, TypeError):
            return jsonify({"ok": False, "message": "POS ara toplamı geçersiz!"}), 400
        if e_pos < 0:
            return jsonify({"ok": False, "message": "POS ara toplamı negatif olamaz!"}), 400

    summary = cloud_db.get_cash_summary(
        business_date=b_date,
        user_id=user_id,
        counted_cash=c_cash,
        entered_pos_total=e_pos,
        exclude_midday_transfer=True,
    )
    cash_cmp = summary["comparison"]["cash"]
    pos_cmp = summary["comparison"]["pos"]
    cash_has_diff = cash_cmp["diff"] is not None and abs(float(cash_cmp["diff"])) >= 0.005
    pos_has_diff = (e_pos is not None) and pos_cmp["diff"] is not None and abs(float(pos_cmp["diff"])) >= 0.005
    has_diff = bool(cash_has_diff or pos_has_diff)

    warnings = []
    if cash_cmp["status"] == "shortage":
        warnings.append(f"Nakit kasada {abs(float(cash_cmp['diff'])):.2f} ₺ AÇIK (eksik) var")
    elif cash_cmp["status"] == "surplus":
        warnings.append(f"Nakit kasada +{float(cash_cmp['diff']):.2f} ₺ FAZLALIK var")
    if e_pos is not None:
        if pos_cmp["status"] == "shortage":
            warnings.append(f"POS ara toplamında {abs(float(pos_cmp['diff'])):.2f} ₺ AÇIK (eksik) var")
        elif pos_cmp["status"] == "surplus":
            warnings.append(f"POS ara toplamında +{float(pos_cmp['diff']):.2f} ₺ FAZLALIK var")

    insist = bool(data.get("insist", False))
    if has_diff:
        if insist:
            emp_msg = "📲 Öğle sayımınız patrona bildirilerek kaydedilecek. Lütfen şimdi tüm 100 ₺ ve 200 ₺ bütün paraları alt çekmeceye koyunuz!"
        else:
            emp_msg = f"⚠️ Öğle kasa kontrolünde fark tespit edildi: {', '.join(warnings)}. Lütfen kasadaki parayı tekrar sayıp kontrol ediniz!"
        try:
            c_diff = float(cash_cmp["diff"] or 0.0)
            diff_parts = []
            if abs(c_diff) >= 0.01:
                diff_parts.append(f"Nakit {c_diff:+.2f} ₺ ({'Eksik' if c_diff < 0 else 'Fazla'})")
            if e_pos is not None and pos_cmp["diff"] is not None and abs(float(pos_cmp["diff"])) >= 0.01:
                p_diff = float(pos_cmp["diff"])
                diff_parts.append(f"POS {p_diff:+.2f} ₺ ({'Eksik' if p_diff < 0 else 'Fazla'})")
            _mchk_kwargs = {
                "title": "🚨 Öğle Sonu Sayımda Fark Uyarısı!" if not insist else "🚨 Çalışan Farklı Öğle Sayımını Onayladı!",
                "body": f"{actor['name']}: Öğle kontrolünde {', '.join(diff_parts)} fark tespit edildi (Sayılan Nakit: {c_cash:.2f} ₺).",
                "url": f"/?open=day-close-slip&date={b_date}",
                "tag": f"midday-check-diff-{b_date}",
                "user_id": user_id,
                "event_id": f"midday_check_diff:{user_id}:{b_date}:{'insist' if insist else 'check'}:{c_cash}:{e_pos}",
                "coalesce_key": f"midday_check_diff:{user_id}:{b_date}",
                "coalesce_window_sec": 60,
            }
            if is_real_push_allowed():
                threading.Thread(target=send_push_to_all, kwargs=_mchk_kwargs, daemon=True).start()
            else:
                send_push_to_all(**_mchk_kwargs)
        except Exception:
            pass
    else:
        emp_msg = "✅ Öğle kasa sayımınız tam tutuyor! Lütfen şimdi tüm 100 ₺ ve 200 ₺ bütün paraları alt çekmeceye koyunuz."

    return jsonify({
        "ok": True,
        "has_difference": has_diff,
        "insisted": insist,
        "cash_status": cash_cmp["status"],
        "cash_diff": cash_cmp["diff"],
        "pos_status": pos_cmp["status"] if e_pos is not None else "skipped",
        "pos_diff": pos_cmp["diff"] if e_pos is not None else None,
        "employee_message": emp_msg,
    })


@app.route("/api/cash-day/midday/close", methods=["POST"])
def close_midday_cash_route():
    """Öğle sonu kapamasını tamamlar, alt çekmeceye konulan 100/200 ₺ tutarını kaydeder ve Patron'a bildirim yollar."""
    denied = enforce_permission("cash_day:close", "MIDDAY_CASH_CLOSE")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.get_json(silent=True) or {}
    today_str = get_turkey_now_str("%Y-%m-%d")
    b_date = str(data.get("business_date") or data.get("date") or today_str).strip()[:10]
    if b_date != today_str and not has_permission(actor["role"], "day:reopen"):
        log_unauthorized_attempt(
            action="PAST_MIDDAY_CLOSE",
            resource="POST /api/cash-day/midday/close",
            actor=actor,
            user_id=user_id,
            ip_address=actor.get("ip_address"),
            details={"requested_date": b_date},
            db=cloud_db.db,
        )
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Çalışan sadece bugünün öğle sonu kapamasını yapabilir."}), 403

    confirm_high = bool(data.get("confirm_high_amount", False))
    cash_val = validate_monetary_amount(
        data.get("counted_cash"),
        field_label="Öğle sayılan nakit",
        allow_zero=True,
        confirm_high_amount=confirm_high,
    )
    if not cash_val["ok"]:
        return jsonify({
            "ok": False,
            "message": cash_val["message"],
            "requires_confirmation": cash_val["requires_confirmation"],
        }), (409 if cash_val["requires_confirmation"] else 400)

    lower_val = validate_monetary_amount(
        data.get("lower_drawer_cash"),
        field_label="Alt çekmeceye konulan 100/200 ₺ bütün para",
        allow_zero=True,
        confirm_high_amount=confirm_high,
    )
    if not lower_val["ok"]:
        return jsonify({
            "ok": False,
            "message": lower_val["message"],
            "requires_confirmation": lower_val["requires_confirmation"],
        }), (409 if lower_val["requires_confirmation"] else 400)

    raw_upper = data.get("upper_drawer_cash")
    upper_val = None
    if raw_upper is not None and str(raw_upper).strip() != "":
        up_chk = validate_monetary_amount(
            raw_upper,
            field_label="Üst çekmecede kalan bozuk para",
            allow_zero=True,
            confirm_high_amount=confirm_high,
        )
        if not up_chk["ok"]:
            return jsonify({
                "ok": False,
                "message": up_chk["message"],
                "requires_confirmation": up_chk["requires_confirmation"],
            }), (409 if up_chk["requires_confirmation"] else 400)
        upper_val = up_chk["value"]

    raw_pos = data.get("entered_pos_total")
    pos_val = None
    if raw_pos is not None and str(raw_pos).strip() != "":
        pos_chk = validate_monetary_amount(
            raw_pos,
            field_label="Öğle POS ara toplamı",
            allow_zero=True,
            confirm_high_amount=confirm_high,
        )
        if not pos_chk["ok"]:
            return jsonify({
                "ok": False,
                "message": pos_chk["message"],
                "requires_confirmation": pos_chk["requires_confirmation"],
            }), (409 if pos_chk["requires_confirmation"] else 400)
        pos_val = pos_chk["value"]

    ok, msg, payload = cloud_db.close_midday_cash(
        counted_cash=cash_val["value"],
        lower_drawer_cash=lower_val["value"],
        upper_drawer_cash=upper_val,
        entered_pos_total=pos_val,
        business_date=b_date,
        closing_note=str(data.get("closing_note") or "").strip(),
        confirm_insist=bool(data.get("confirm_insist", False)),
        user_id=user_id,
        actor=actor,
    )
    patron_notification = None
    if ok and isinstance(payload, dict):
        notify_data_change(user_id)
        try:
            pref_enabled = True
            try:
                pref_data = ops_security_service.get_notification_preferences(user_id)
                pref_enabled = bool((pref_data.get("preferences") or {}).get("midday_close", True))
            except Exception:
                pref_enabled = True

            s = payload.get("summary") or {}
            mrec = payload.get("midday_reconciliation") or {}
            day_d = s.get("day") or {}
            has_diff = bool(payload.get("has_difference"))
            closed_by = str(day_d.get("midday_closed_by") or actor.get("name") or "Çalışan")
            closed_at = str(day_d.get("midday_closed_at") or get_turkey_now_str())
            closed_hhmm = closed_at.split(" ")[1][:5] if " " in closed_at else closed_at[-8:-3]

            m_lower = float(day_d.get("midday_lower_drawer_cash") or 0.0)
            m_upper = float(day_d.get("midday_upper_drawer_cash") or 0.0)
            m_exp_cash = float(day_d.get("midday_expected_cash") or 0.0)
            m_cnt_cash = float(day_d.get("midday_counted_cash") or 0.0)
            m_c_diff = float(day_d.get("midday_cash_diff") or 0.0)
            m_ent_pos = day_d.get("midday_entered_pos")
            m_exp_pos = float(day_d.get("midday_expected_pos") or 0.0)
            m_p_diff = float(day_d.get("midday_pos_diff") or 0.0)

            def _tl_m(v: Any) -> str:
                return f"{float(v or 0.0):,.2f} ₺".replace(",", "X").replace(".", ",").replace("X", ".")

            lines = [
                f"📅 {b_date} {closed_hhmm} • Yapan: {closed_by}",
                f"⬇️ ALT ÇEKMECEYE KONULAN (100/200 ₺): {_tl_m(m_lower)}",
                f"🪙 Üst Çekmecede Kalan Bozuk: {_tl_m(m_upper)}",
                f"💵 Öğle Kasa: Sist {_tl_m(m_exp_cash)} / Say {_tl_m(m_cnt_cash)} (Fark: {m_c_diff:+.2f} ₺)",
            ]
            if m_ent_pos is not None:
                lines.append(
                    f"💳 Öğle POS: Sist {_tl_m(m_exp_pos)} / Gir {_tl_m(m_ent_pos)} (Fark: {m_p_diff:+.2f} ₺)"
                )
            lines.append(
                f"📊 Öğleye Kadar Ciro: {_tl_m(mrec.get('total_revenue'))} (Nakit: {_tl_m(mrec.get('cash_sales'))} | POS: {_tl_m(mrec.get('pos_sales'))})"
            )
            c_note = str(day_d.get("midday_closing_note") or "").strip()
            if c_note:
                lines.append(f"Not: {c_note}")

            push_title = (
                f"🚨 Öğle Sonu (Fark Var) — Alt Çekmece: {_tl_m(m_lower)}"
                if has_diff
                else f"☀️ Öğle Sonu Alındı — Alt Çekmece: {_tl_m(m_lower)}"
            )
            push_body = "\n".join(lines)
            patron_notification = {"title": push_title, "body": push_body}
            if pref_enabled:
                _md_kwargs = {
                    "title": push_title,
                    "body": push_body,
                    "url": f"/?open=day-close-slip&date={b_date}",
                    "tag": f"midday-close-{b_date}",
                    "user_id": user_id,
                    "event_id": f"midday_close:{user_id}:{b_date}:{closed_at}",
                }
                if is_real_push_allowed():
                    threading.Thread(target=send_push_to_all, kwargs=_md_kwargs, daemon=True).start()
                else:
                    send_push_to_all(**_md_kwargs)
        except Exception:
            pass

    resp_summary = payload.get("summary") if isinstance(payload, dict) else None
    resp_midday = payload.get("midday") if isinstance(payload, dict) else None
    if actor["role"] != "patron" and isinstance(resp_summary, dict):
        resp_midday = cloud_db.build_midday_status(resp_summary.get("day"), blind_mode=True)
        resp_summary["midday"] = resp_midday

    return jsonify({
        "ok": ok,
        "message": msg,
        "midday": resp_midday,
        "summary": resp_summary if actor["role"] == "patron" else None,
        "patron_notification": patron_notification if actor["role"] == "patron" else None,
    }), (200 if ok else 400)


@app.route("/api/cash-day/drawer-transfer/snooze", methods=["POST"])
def snooze_drawer_limit_route():
    """600 ₺ üst çekmece limit uyarısını müşteri yoğunluğunda kısa süreli (varsayılan 5 dk) erteler."""
    denied = enforce_permission("cash_day:close", "DRAWER_LIMIT_SNOOZE")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.get_json(silent=True) or {}
    b_date = str(data.get("business_date") or get_turkey_now_str("%Y-%m-%d")).strip()[:10]
    try:
        minutes = int(data.get("minutes", 5))
    except (ValueError, TypeError):
        minutes = 5
    ok, msg, alert = cloud_db.snooze_drawer_limit_alert(
        business_date=b_date,
        minutes=minutes,
        user_id=user_id,
        actor=actor,
    )
    return jsonify({"ok": ok, "message": msg, "upper_drawer_alert": alert}), (200 if ok else 400)


@app.route("/api/cash-day/drawer-transfer/check-blind", methods=["POST"])
def check_blind_drawer_transfer_route():
    """600 ₺ üst çekmece limit uyarısında bütün para + kalan bozuk para sayımını kör kontrol eder."""
    denied = enforce_permission("cash_day:close", "DRAWER_TRANSFER_BLIND_CHECK")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.get_json(silent=True) or {}
    b_date = str(data.get("business_date") or get_turkey_now_str("%Y-%m-%d")).strip()[:10]
    try:
        t_amt = float(data.get("transfer_amount") or 0.0)
        rem_amt = float(data.get("remaining_upper_cash") or 0.0)
    except (ValueError, TypeError):
        return jsonify({"ok": False, "message": "Lütfen bütün para ve bozuk para tutarlarını sayısal giriniz!"}), 400

    ok, msg, res = cloud_db.transfer_upper_to_lower_drawer(
        transfer_amount=t_amt,
        remaining_upper_cash=rem_amt,
        denominations=data.get("denominations"),
        business_date=b_date,
        check_only=True,
        user_id=user_id,
        actor=actor,
    )
    if not ok:
        return jsonify({"ok": False, "message": msg}), 400
    # Çalışan kör modda kesin fark tutarını açık göstermeden uyarı mesajı döner
    if actor["role"] != "patron" and isinstance(res, dict):
        return jsonify({
            "ok": True,
            "has_difference": bool(res.get("has_difference")),
            "cash_status": res.get("cash_status"),
            "employee_message": (
                "⚠️ Saydığınız toplam tutar (bütün + bozuk para) sistemdeki kasa bakiyesiyle uyuşmuyor! Lütfen bütün ve bozuk paraları tekrar sayınız."
                if res.get("has_difference")
                else "✅ Bütün para ve bozuk para sayımınız tam tutuyor! Bütün paraları alt çekmeceye aktarabilirsiniz."
            ),
        })
    return jsonify({"ok": True, **(res or {}), "employee_message": msg})


@app.route("/api/cash-day/drawer-transfer", methods=["POST"])
def submit_drawer_transfer_route():
    """600 ₺ limit aşımında bütün paraların sayımını ve alt çekmeceye aktarımını kaydeder."""
    denied = enforce_permission("cash_day:close", "DRAWER_LIMIT_TRANSFER")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.get_json(silent=True) or {}
    today_str = get_turkey_now_str("%Y-%m-%d")
    b_date = str(data.get("business_date") or today_str).strip()[:10]
    confirm_high = bool(data.get("confirm_high_amount", False))

    tf_chk = validate_monetary_amount(
        data.get("transfer_amount"),
        field_label="Alt çekmeceye alınan bütün para",
        allow_zero=False,
        confirm_high_amount=confirm_high,
    )
    if not tf_chk["ok"]:
        return jsonify({
            "ok": False,
            "message": tf_chk["message"],
            "requires_confirmation": tf_chk["requires_confirmation"],
        }), (409 if tf_chk["requires_confirmation"] else 400)

    rem_chk = validate_monetary_amount(
        data.get("remaining_upper_cash", 0),
        field_label="Üst çekmecede kalan bozuk para",
        allow_zero=True,
        confirm_high_amount=confirm_high,
    )
    if not rem_chk["ok"]:
        return jsonify({
            "ok": False,
            "message": rem_chk["message"],
            "requires_confirmation": rem_chk["requires_confirmation"],
        }), (409 if rem_chk["requires_confirmation"] else 400)

    ok, msg, payload = cloud_db.transfer_upper_to_lower_drawer(
        transfer_amount=tf_chk["value"],
        remaining_upper_cash=rem_chk["value"],
        denominations=data.get("denominations") if isinstance(data.get("denominations"), dict) else None,
        business_date=b_date,
        note=str(data.get("note") or "").strip(),
        confirm_insist=bool(data.get("confirm_insist", False)),
        check_only=False,
        user_id=user_id,
        actor=actor,
    )
    if ok and isinstance(payload, dict):
        notify_data_change(user_id)
        try:
            tf = payload.get("transfer") or {}
            den_map = tf.get("denominations") or {}
            den_txt = ", ".join(f"{cnt}×{bk}₺" for bk, cnt in den_map.items() if cnt)
            has_d = bool(payload.get("has_difference"))
            c_diff = float(tf.get("cash_diff") or 0.0)
            p_title = (
                f"🚨 Alt Çekmece Aktarımı (Fark: {c_diff:+.2f} ₺) — {tf_chk['value']:.2f} ₺"
                if has_d
                else f"⬇️ Alt Çekmeceye Bütün Para Alındı — {tf_chk['value']:.2f} ₺"
            )
            p_body = (
                f"{actor['name']} ({tf.get('hhmm', '')}): Alt çekmeceye {tf_chk['value']:.2f} ₺ bütün para koydu"
                f"{f' ({den_txt})' if den_txt else ''}. Üst çekmecede kalan bozuk: {rem_chk['value']:.2f} ₺."
                + (f" Sayım farkı: {c_diff:+.2f} ₺." if has_d else " Kasa sayımı tam denk.")
            )
            ops_svc = getattr(_desktop_bp, "ops_service", None) if "_desktop_bp" in globals() else None
            if ops_svc is not None:
                ops_svc.dispatch_event_notification(
                    event_type="drawer_limit_transfer",
                    title=p_title,
                    body=p_body,
                    url=f"/?open=shift-summary&date={b_date}",
                    tag=f"drawer-tf-{b_date}",
                    event_uuid=f"drawer_tf:{user_id}:{tf.get('id')}",
                    user_id=user_id,
                    async_send=True,
                )
        except Exception:
            pass

    resp_sum = payload.get("summary") if isinstance(payload, dict) else None
    if actor["role"] != "patron" and isinstance(resp_sum, dict):
        resp_sum = {
            "business_date": resp_sum.get("business_date"),
            "is_open": resp_sum.get("is_open"),
            "is_closed": resp_sum.get("is_closed"),
            "midday": cloud_db.build_midday_status(resp_sum.get("day"), blind_mode=True),
            "upper_drawer_alert": cloud_db.build_upper_drawer_alert(
                resp_sum.get("day"),
                current_upper_cash=float(resp_sum.get("expected_cash") or 0.0),
                limit_tl=float(resp_sum.get("upper_drawer_limit") or 600.0),
                blind_mode=True,
            ),
        }
    return jsonify({
        "ok": ok,
        "message": msg,
        "transfer": payload.get("transfer") if (isinstance(payload, dict) and actor["role"] == "patron") else None,
        "summary": resp_sum,
    }), (200 if ok else 400)


@app.route("/api/settings/cash-drawer-limit", methods=["GET", "POST"])
def handle_cash_drawer_limit_setting():
    user_id = get_current_user_id()
    if request.method == "POST":
        denied = enforce_permission("settings:manage", "CASH_DRAWER_LIMIT_UPDATE")
        if denied:
            return denied
        data = request.get_json(silent=True) or {}
        try:
            new_lim = float(data.get("limit_tl") or 600.0)
        except (ValueError, TypeError):
            return jsonify({"ok": False, "message": "Geçerli bir limit tutarı giriniz!"}), 400
        saved = cloud_db.save_cash_drawer_limit(new_lim, user_id=user_id)
        notify_data_change(user_id)
        return jsonify({"ok": True, "limit_tl": saved, "message": f"✅ Kasa üst çekmece uyarı limiti {saved:.0f} ₺ olarak güncellendi."})
    return jsonify({"ok": True, "limit_tl": cloud_db.get_cash_drawer_limit(user_id=user_id)})


@app.route("/api/day/reopen", methods=["POST"])
def reopen_day_route():
    """Kapanan günü sadece Patron yetkisiyle yeniden açar ve denetim kaydına işler."""
    denied = enforce_permission("day:reopen", "DAY_REOPEN")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.json or {}
    target_date = str(data.get("date") or data.get("business_date") or get_turkey_now_str("%Y-%m-%d")).strip()[:10]
    reason = str(data.get("reason") or "").strip()

    ok, msg, day_rec = cloud_db.reopen_cash_day(
        business_date=target_date,
        reason=reason,
        user_id=user_id,
        actor=actor,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg, "day": day_rec}), (200 if ok else 400)


# ════════════════════════════════════════════════════════════════════
# VERESİYE / CARİ HESAP & TAHSİLAT UÇ NOKTALARI
# ════════════════════════════════════════════════════════════════════
@app.route("/api/credit/customers", methods=["GET", "POST"])
def handle_credit_customers():
    denied = enforce_permission("credit:view", "CREDIT_CUSTOMERS_ACCESS")
    if denied:
        return denied
    user_id = get_current_user_id()

    if request.method == "POST":
        data = request.json or {}
        name = str(data.get("name") or "").strip()
        phone = str(data.get("phone") or "").strip()
        note = str(data.get("note") or "").strip()
        actor = get_current_actor()
        ok, msg, rec = cloud_db.get_or_create_credit_customer(
            name=name, phone=phone, note=note, user_id=user_id, actor=actor
        )
        if ok:
            notify_data_change(user_id)
        return jsonify({"ok": ok, "message": msg, "customer": rec}), (200 if ok else 400)

    search = request.args.get("search", "")
    res = cloud_db.get_credit_customers(user_id=user_id, search=search)
    return jsonify({"ok": True, **res})


# ════════════════════════════════════════════════════════════════════
# POS MÜŞTERİ KAYIT & ARAMA (CRM REHBERİ) UÇ NOKTALARI
# ════════════════════════════════════════════════════════════════════
@app.route("/api/crm/customers", methods=["GET", "POST"])
def handle_crm_customers():
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401

    if request.method == "POST":
        denied = enforce_permission("crm:customer_create", "CRM_CUSTOMER_CREATE")
        if denied:
            return denied
        data = request.json or {}
        actor = get_current_actor()
        tags = data.get("tags")
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        ok, msg, customer = cloud_db.create_or_update_crm_customer(
            first_name=str(data.get("first_name") or "").strip(),
            last_name=str(data.get("last_name") or "").strip(),
            full_name=str(data.get("full_name") or "").strip(),
            phone=str(data.get("phone") or "").strip(),
            email=str(data.get("email") or "").strip(),
            custom_title=str(data.get("custom_title") or "").strip(),
            tags=tags if isinstance(tags, list) else [],
            note=str(data.get("note") or "").strip(),
            source=str(data.get("source") or "pos").strip(),
            whatsapp_opt_in=bool(data.get("whatsapp_opt_in", True)),
            email_opt_in=bool(data.get("email_opt_in", True)),
            customer_id=data.get("id"),
            linked_credit_customer_id=data.get("linked_credit_customer_id"),
            user_id=user_id,
            actor=actor,
        )
        if ok:
            notify_data_change(user_id)
        return jsonify({"ok": ok, "message": msg, "customer": customer}), (200 if ok else 400)

    denied = enforce_permission("crm:customer_view", "CRM_CUSTOMERS_ACCESS")
    if denied:
        return denied
    search = request.args.get("search", "")
    customers = cloud_db.get_crm_customers(user_id=user_id, search=search, include_legacy=True)
    return jsonify({"ok": True, "customers": customers, "count": len(customers)})


@app.route("/api/credit/customers/<int:customer_id>", methods=["GET"])
def get_credit_customer_detail_route(customer_id: int):
    denied = enforce_permission("credit:view", "CREDIT_CUSTOMER_DETAIL")
    if denied:
        return denied
    user_id = get_current_user_id()
    detail = cloud_db.get_credit_customer_detail(customer_id=customer_id, user_id=user_id)
    if not detail:
        return jsonify({"ok": False, "message": "Cari müşteri bulunamadı!"}), 404
    return jsonify({"ok": True, **detail})


@app.route("/api/credit/collections", methods=["POST"])
def add_credit_collection_route():
    """Sadece borç ödemesi (Tahsilat - Nakit veya POS) alır."""
    denied = enforce_permission("credit:collect", "CREDIT_COLLECTION_CREATE")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.json or {}

    customer_id = data.get("customer_id")
    if not customer_id:
        return jsonify({"ok": False, "message": "Tahsilat için müşteri seçilmesi zorunludur!"}), 400

    tx_date = data.get("tx_date")
    b_date = str(tx_date).strip()[:10] if (tx_date and str(tx_date).strip()) else get_turkey_now_str("%Y-%m-%d")
    day = cloud_db.get_cash_day(business_date=b_date, user_id=user_id)
    if day and str(day.get("status") or "").lower() == "closed":
        return jsonify({
            "ok": False,
            "day_closed": True,
            "message": f"🔒 {b_date} günü kapatılmıştır! Kapanan güne tahsilat girilemez.",
        }), 409
    if not day or day.get("status") != "open":
        return jsonify({
            "ok": False,
            "day_not_open": True,
            "message": "⚠️ Gün açılışı yapılmadı! Tahsilat alabilmek için önce açılış kasasını girerek günü açınız.",
        }), 409

    confirm_high = bool(data.get("confirm_high_amount", False))
    val_check = validate_monetary_amount(
        data.get("amount"),
        field_label="Tahsilat tutarı",
        allow_zero=False,
        confirm_high_amount=confirm_high,
    )
    if not val_check["ok"]:
        return jsonify({
            "ok": False,
            "message": val_check["message"],
            "requires_confirmation": val_check["requires_confirmation"],
            "amount": val_check["value"],
        }), (409 if val_check["requires_confirmation"] else 400)

    ok, msg, rec = cloud_db.add_credit_collection(
        customer_id=int(customer_id),
        amount=val_check["value"],
        payment_method=data.get("payment_method", "nakit"),
        clear_remaining_debt=bool(data.get("clear_remaining_debt", False)),
        note=str(data.get("note") or "").strip(),
        tx_date=tx_date,
        user_id=user_id,
        actor=actor,
        idempotency_key=data.get("idempotency_key") or request.headers.get("X-Idempotency-Key"),
        device_id=(request.headers.get("X-Device-Id") or "").strip()[:80] or None,
    )
    if ok:
        notify_data_change(user_id)
        try:
            if "_desktop_bp" in globals() and hasattr(_desktop_bp, "ops_service") and not (rec or {}).get("deduplicated"):
                _desktop_bp.ops_service.dispatch_event_notification(
                    event_type="credit_collection",
                    title=f"💵 Veresiye Tahsilatı: {val_check['value']:,.2f} ₺",
                    body=f"Müşteri: {(rec or {}).get('customer_name') or customer_id} | İşlem: {actor.get('name')} | Yöntem: {data.get('payment_method', 'nakit')}",
                    url=f"/?open=credit&customer_id={customer_id}",
                    tag=f"credit-col-{customer_id}",
                    event_uuid=f"credit_collection:{user_id}:{(rec or {}).get('id') or data.get('idempotency_key') or ''}",
                    user_id=user_id,
                    async_send=True,
                )
        except Exception:
            pass
    return jsonify({
        "ok": ok,
        "message": msg,
        "collection": rec,
        "recent_sales": cloud_db.get_recent_sales(user_id=user_id, limit=5) if ok else [],
    }), (200 if ok else 400)


# ════════════════════════════════════════════════════════════════════
# POS GÜNLÜK KENDİ HATASINI DÜZELTME / İPTAL & HIZLI PATRON ÇEKİM UÇ NOKTALARI
# (Sadece bugünün açık kasa gününde çalışır; her işlem audit_logs'a işlenir)
# ════════════════════════════════════════════════════════════════════
def _ensure_open_today_for_pos(user_id: int) -> tuple[Optional[str], Optional[tuple]]:
    today_str = get_turkey_now_str("%Y-%m-%d")
    day = cloud_db.get_cash_day(business_date=today_str, user_id=user_id)
    if day and str(day.get("status") or "").lower() == "closed":
        return None, (jsonify({"ok": False, "day_closed": True, "message": f"🔒 {today_str} günü kapatılmıştır! Kapanan günde işlem yapılamaz."}), 409)
    if not day or day.get("status") != "open":
        return None, (jsonify({"ok": False, "day_not_open": True, "message": "⚠️ Önce sabah kasasını girerek günü açınız!"}), 409)
    return today_str, None


@app.route("/api/pos/patron-withdraw", methods=["POST"])
def pos_quick_patron_withdraw_route():
    """POS ekranından şifre değiştirmeye veya not yazmaya gerek kalmadan hızlı 'Patron Nakit Aldı' kaydı."""
    denied = enforce_permission("sale:create", "POS_PATRON_WITHDRAW")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    _, err_resp = _ensure_open_today_for_pos(user_id)
    if err_resp:
        return err_resp

    data = request.json or {}
    confirm_high = bool(data.get("confirm_high_amount", False))
    val_check = validate_monetary_amount(
        data.get("amount"),
        field_label="Patron nakit çekim tutarı",
        allow_zero=False,
        confirm_high_amount=confirm_high,
    )
    if not val_check["ok"]:
        return jsonify({
            "ok": False,
            "message": val_check["message"],
            "requires_confirmation": val_check["requires_confirmation"],
            "amount": val_check["value"],
        }), (409 if val_check["requires_confirmation"] else 400)

    source = str(data.get("source") or "upper").strip().lower()
    is_lower = source == "lower"
    cat = "patron_alt_cekmece" if is_lower else "patron_cekis"
    default_desc = "Patron alt çekmeceden nakit aldı" if is_lower else "Patron üst çekmeceden (kasadan) nakit aldı"
    desc = str(data.get("note") or data.get("description") or "").strip() or default_desc
    ok, msg, mov = cloud_db.add_cash_movement(
        movement_type="kasa_cikis",
        category=cat,
        amount=val_check["value"],
        description=desc,
        user_id=user_id,
        actor=actor,
    )
    vault_bal = None
    if ok:
        vault_bal = cloud_db.get_lower_drawer_vault(user_id=user_id)["balance"]
        msg = (
            f"⬇️ Alt çekmeceden {val_check['value']:.2f} ₺ Patron nakit çıkışı kaydedildi (Kalan alt çekmece: {vault_bal:.2f} ₺)."
            if is_lower
            else f"💵 Üst çekmeceden {val_check['value']:.2f} ₺ Patron nakit çıkışı kaydedildi."
        )
        notify_data_change(user_id)
        try:
            mov_id = mov.get("id") if isinstance(mov, dict) else int(time.time() * 1000)
            _pw_kwargs = {
                "title": (f"⬇️ Patron Alt Çekmeceden Nakit Aldı — {val_check['value']:.2f} ₺" if is_lower else f"💸 Patron Nakit Aldı — {val_check['value']:.2f} ₺"),
                "body": f"{'Alt çekmeceden' if is_lower else 'Üst çekmeceden'} {val_check['value']:.2f} ₺ patron nakit çıkışı yapıldı.\nKaydeden: {actor.get('name', 'Kullanıcı')}\nAçıklama: {desc}",
                "url": "/",
                "tag": f"patron-withdraw-{mov_id}",
                "user_id": user_id,
                "event_id": f"patron_withdraw:{user_id}:{mov_id}",
            }
            if is_real_push_allowed():
                threading.Thread(target=send_push_to_all, kwargs=_pw_kwargs, daemon=True).start()
            else:
                send_push_to_all(**_pw_kwargs)
        except Exception as _e_pw2:
            logger.debug(f"POS patron nakit çekim bildirimi uyarısı: {_e_pw2}")
    return jsonify({"ok": ok, "message": msg, "source": ("lower" if is_lower else "upper"), "lower_drawer_vault_balance": vault_bal, "movement": mov}), (200 if ok else 400)


@app.route("/api/cash-day/lower-drawer", methods=["GET"])
def get_lower_drawer_vault_route():
    user_id = get_current_user_id()
    vault = cloud_db.get_lower_drawer_vault(user_id=user_id)
    summary = cloud_db.get_cash_summary(user_id=user_id)
    return jsonify({
        "ok": True,
        "balance": vault["balance"],
        "updated_at": vault["updated_at"],
        "history": vault["history"],
        "today_transferred": summary.get("total_lower_drawer_cash", 0.0),
        "today_patron_withdrawals": summary.get("lower_drawer_patron_withdrawals", 0.0),
        "upper_drawer_cash": summary.get("expected_cash", 0.0),
    })


@app.route("/api/cash-day/lower-drawer/set", methods=["POST"])
def set_lower_drawer_vault_route():
    denied = enforce_permission("cash:patron_withdraw", "LOWER_DRAWER_SET")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    data = request.json or {}
    val_check = validate_monetary_amount(data.get("balance"), field_label="Alt çekmece tutarı", allow_zero=True, confirm_high_amount=True)
    if not val_check["ok"]:
        return jsonify({"ok": False, "message": val_check["message"]}), 400
    reason = str(data.get("reason") or "Patron alt çekmece bakiye kalibrasyonu").strip()
    vault = cloud_db.set_lower_drawer_vault_balance(val_check["value"], reason=reason, actor=actor, user_id=user_id)
    notify_data_change(user_id)
    return jsonify({"ok": True, "message": f"✅ Alt çekmece bakiyesi {vault['balance']:.2f} ₺ olarak güncellendi.", **vault})


@app.route("/api/pos/recent-sales/<int:sale_id>/update", methods=["POST"])
def pos_update_recent_sale_route(sale_id: int):
    """POS Son 5 İşlem panelinden bugüne ait bir satışı düzenler (ödeme türü, tutar, müşteri)."""
    denied = enforce_permission("sale:create", "POS_RECENT_SALE_UPDATE")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    today_str, err_resp = _ensure_open_today_for_pos(user_id)
    if err_resp:
        return err_resp

    with cloud_db.db.get_connection() as conn:
        s_row = conn.execute("SELECT sold_at FROM sales WHERE id = ?", (sale_id,)).fetchone()
    if not s_row:
        return jsonify({"ok": False, "message": "Satış kaydı bulunamadı!"}), 404
    if str(s_row["sold_at"] or "")[:10] != today_str and not has_permission(actor["role"], "sale:edit"):
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Sadece bugüne ait son satışlar düzenlenebilir."}), 403

    data = request.json or {}
    confirm_high = bool(data.get("confirm_high_amount", False))
    new_total = None
    if data.get("total_amount") is not None and str(data.get("total_amount")).strip() != "":
        chk = validate_monetary_amount(data.get("total_amount"), field_label="Satış tutarı", allow_zero=True, confirm_high_amount=confirm_high)
        if not chk["ok"]:
            return jsonify({"ok": False, "message": chk["message"], "requires_confirmation": chk["requires_confirmation"]}), (409 if chk["requires_confirmation"] else 400)
        new_total = chk["value"]

    ok, msg, updated = cloud_db.update_pos_sale(
        sale_id=sale_id,
        payment_method=data.get("payment_method"),
        total_amount=new_total,
        customer_id=data.get("customer_id"),
        customer_name=data.get("customer_name"),
        note=data.get("note"),
        user_id=user_id,
        actor=actor,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({
        "ok": ok,
        "message": msg,
        "sale": updated,
        "recent_sales": cloud_db.get_recent_sales(user_id=user_id, limit=5) if ok else [],
    }), (200 if ok else 400)


@app.route("/api/pos/recent-sales/<int:sale_id>/cancel", methods=["POST"])
def pos_cancel_recent_sale_route(sale_id: int):
    """POS Son 5 İşlem panelinden bugüne ait bir satışı iptal eder; stok ve cari bakiyeyi geri alır, Patron raporuna düşürür."""
    denied = enforce_permission("sale:create", "POS_RECENT_SALE_CANCEL")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    today_str, err_resp = _ensure_open_today_for_pos(user_id)
    if err_resp:
        return err_resp

    with cloud_db.db.get_connection() as conn:
        s_row = conn.execute("SELECT sold_at FROM sales WHERE id = ?", (sale_id,)).fetchone()
    if not s_row:
        return jsonify({"ok": False, "message": "Satış kaydı bulunamadı!"}), 404
    if str(s_row["sold_at"] or "")[:10] != today_str and not has_permission(actor["role"], "sale:cancel"):
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Sadece bugüne ait son satışlar iptal edilebilir."}), 403

    data = request.json or {}
    reason = str(data.get("cancel_reason") or "Yanlış ürün / barkod girişi").strip()
    note = str(data.get("cancel_note") or "POS Son 5 İşlem ekranından iptal edildi").strip()
    ok, msg = cloud_db.cancel_sale(
        sale_id=sale_id,
        cancel_reason=reason,
        cancel_note=note,
        user_id=user_id,
        restore_stock=True,
        actor=actor,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({
        "ok": ok,
        "message": msg,
        "recent_sales": cloud_db.get_recent_sales(user_id=user_id, limit=5) if ok else [],
    }), (200 if ok else 400)


@app.route("/api/pos/recent-collections/<int:tx_id>/cancel", methods=["POST"])
def pos_cancel_recent_collection_route(tx_id: int):
    """POS Son 5 İşlem panelinden bugüne ait bir veresiye tahsilatını iptal eder."""
    denied = enforce_permission("credit:collect", "POS_RECENT_COLLECTION_CANCEL")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    today_str, err_resp = _ensure_open_today_for_pos(user_id)
    if err_resp:
        return err_resp

    with cloud_db.db.get_connection() as conn:
        c_row = conn.execute("SELECT tx_date FROM credit_transactions WHERE id = ?", (tx_id,)).fetchone()
    if not c_row:
        return jsonify({"ok": False, "message": "Tahsilat kaydı bulunamadı!"}), 404
    if str(c_row["tx_date"] or "")[:10] != today_str and not has_permission(actor["role"], "credit:cancel"):
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Sadece bugüne ait tahsilatlar iptal edilebilir."}), 403

    data = request.json or {}
    reason = str(data.get("cancel_reason") or "Yanlış tutar / miktar girişi").strip()
    note = str(data.get("cancel_note") or "POS Son 5 İşlem ekranından iptal edildi").strip()
    ok, msg = cloud_db.cancel_credit_collection(
        tx_id=tx_id,
        cancel_reason=reason,
        cancel_note=note,
        user_id=user_id,
        actor=actor,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({
        "ok": ok,
        "message": msg,
        "recent_sales": cloud_db.get_recent_sales(user_id=user_id, limit=5) if ok else [],
    }), (200 if ok else 400)


@app.route("/api/pos/expenses/<int:expense_id>/update", methods=["POST"])
def pos_update_today_expense_route(expense_id: int):
    """Bugünün açık kasa gününde girilmiş hatalı gideri (örn: 500 ₺ -> 50 ₺) ve notunu günceller; Patron raporuna loglar."""
    denied = enforce_permission("cash_day:open", "POS_EXPENSE_UPDATE")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    today_str, err_resp = _ensure_open_today_for_pos(user_id)
    if err_resp:
        return err_resp

    with cloud_db.db.get_connection() as conn:
        e_row = conn.execute("SELECT expense_date FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if not e_row:
        return jsonify({"ok": False, "message": "Gider kaydı bulunamadı!"}), 404
    if str(e_row["expense_date"] or "")[:10] != today_str and not has_permission(actor["role"], "expense:cancel"):
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Sadece bugüne ait giderler düzenlenebilir."}), 403

    data = request.json or {}
    confirm_high = bool(data.get("confirm_high_amount", False))
    chk = validate_monetary_amount(data.get("amount"), field_label="Gider tutarı", allow_zero=False, confirm_high_amount=confirm_high)
    if not chk["ok"]:
        return jsonify({"ok": False, "message": chk["message"], "requires_confirmation": chk["requires_confirmation"]}), (409 if chk["requires_confirmation"] else 400)

    ok, msg, exp = cloud_db.update_expense(
        expense_id=expense_id,
        amount=chk["value"],
        title=data.get("title"),
        note=data.get("note"),
        payment_method=data.get("payment_method"),
        user_id=user_id,
        actor=actor,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg, "expense": exp}), (200 if ok else 400)


@app.route("/api/pos/expenses/<int:expense_id>/cancel", methods=["POST"])
def pos_cancel_today_expense_route(expense_id: int):
    """Bugünün açık kasa gününde girilmiş hatalı gideri iptal eder (silinmiş olarak Patron raporuna düşer)."""
    denied = enforce_permission("cash_day:open", "POS_EXPENSE_CANCEL")
    if denied:
        return denied
    user_id = get_current_user_id()
    actor = get_current_actor()
    today_str, err_resp = _ensure_open_today_for_pos(user_id)
    if err_resp:
        return err_resp

    with cloud_db.db.get_connection() as conn:
        e_row = conn.execute("SELECT expense_date FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if not e_row:
        return jsonify({"ok": False, "message": "Gider kaydı bulunamadı!"}), 404
    if str(e_row["expense_date"] or "")[:10] != today_str and not has_permission(actor["role"], "expense:cancel"):
        return jsonify({"ok": False, "forbidden": True, "message": "🚫 Sadece bugüne ait giderler silinebilir."}), 403

    data = request.json or {}
    reason = str(data.get("cancel_reason") or "Yanlış tutar / miktar girişi").strip()
    note = str(data.get("cancel_note") or "POS gider ekranından silindi").strip()
    ok, msg = cloud_db.cancel_expense(
        expense_id=expense_id,
        cancel_reason=reason,
        cancel_note=note,
        user_id=user_id,
        actor=actor,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/credit/collections/<int:tx_id>", methods=["DELETE"])
@app.route("/api/credit/collections/<int:tx_id>/cancel", methods=["POST"])
def cancel_credit_collection_route(tx_id: int):
    denied = enforce_permission("credit:cancel", "CREDIT_COLLECTION_CANCEL")
    if denied:
        return denied
    user_id = get_current_user_id()
    with cloud_db.db.get_connection() as conn:
        t_row = conn.execute("SELECT tx_date FROM credit_transactions WHERE id = ?", (tx_id,)).fetchone()
    if t_row and t_row["tx_date"] and cloud_db.is_cash_day_closed(business_date=str(t_row["tx_date"])[:10], user_id=user_id):
        return jsonify({"ok": False, "day_closed": True, "message": "🔒 Kapanan güne ait tahsilat iptal edilemez!"}), 409

    data = request.get_json(silent=True) or {}
    cancel_reason = (data.get("cancel_reason") or data.get("reason") or request.args.get("cancel_reason") or "").strip()
    cancel_note = (data.get("cancel_note") or data.get("note") or request.args.get("cancel_note") or "").strip()
    actor = get_current_actor()

    ok, msg = cloud_db.cancel_credit_collection(
        tx_id=tx_id,
        cancel_reason=cancel_reason,
        cancel_note=cancel_note,
        user_id=user_id,
        actor=actor,
    )
    if ok:
        notify_data_change(user_id)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/ai/analyze-sales", methods=["POST"])
def api_analyze_sales():
    denied = enforce_permission("report:view", "AI_ANALYZE_SALES")
    if denied:
        return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401
    start_date = request.json.get("start_date") if request.json else None
    end_date = request.json.get("end_date") if request.json else None
    analytics = cloud_db.get_sales_analytics(user_id=user_id, start_date=start_date, end_date=end_date)
    hours = cloud_db.get_store_hours(user_id=user_id)
    res = ai_service.analyze_sales_and_business(analytics, hours)
    return jsonify(res)


@app.route("/api/settings/store-hours", methods=["GET", "POST"])
def handle_store_hours():
    if request.method == "POST":
        denied = enforce_permission("settings:manage", "STORE_HOURS_UPDATE")
        if denied:
            return denied
    user_id = get_current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "authenticated": False, "message": "Lütfen önce giriş yapınız!"}), 401
    if request.method == "POST":
        data = request.json or {}
        weekday = data.get("weekday", "08:00 - 22:00")
        weekend = data.get("weekend", "09:00 - 23:00")
        cloud_db.save_store_hours(weekday, weekend, user_id=user_id)
        notify_data_change(user_id)
        return jsonify({"ok": True, "message": "İşletme çalışma saatleri başarıyla kaydedildi."})

    hours = cloud_db.get_store_hours(user_id=user_id)
    return jsonify({"ok": True, "store_hours": hours})




@app.route("/api/barcode/decode", methods=["POST"])
def api_decode_barcode():
    """Yüklenen fotoğraftan EXIF oryantasyonunu düzelterek ve çok aşamalı motorla barkod çözer."""
    if "file" not in request.files:
        return jsonify({"ok": False, "message": "Resim bulunamadı!"}), 400

    file = request.files["file"]
    image_bytes = file.read()
    if not image_bytes:
        return jsonify({"ok": False, "message": "Geçersiz veya boş resim dosyası!"}), 400

    try:
        import io
        from PIL import Image, ImageOps
        pil_img = Image.open(io.BytesIO(image_bytes))
        # Telefon kamerası dikey/yatay EXIF oryantasyonunu düzelt
        pil_img = ImageOps.exif_transpose(pil_img)

        # 1. PIL görseliyle doğrudan C++ zxingcpp taraması
        results = decode_barcode_from_frame(pil_img)
        if results and results[0][0] and is_valid_barcode(results[0][0]):
            return jsonify({"ok": True, "barcode": results[0][0]})

        # 2. NumPy / OpenCV çok katmanlı filtreleme ve tarama
        try:
            rgb_arr = np.array(pil_img.convert("RGB"))
            bgr_frame = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2BGR)
            results = decode_barcode_from_frame(bgr_frame)
            if results and results[0][0] and is_valid_barcode(results[0][0]):
                return jsonify({"ok": True, "barcode": results[0][0]})
        except Exception:
            pass

    except Exception as exc:
        logger.error(f"Mobil barkod çözme hatası: {exc}")

    return jsonify({"ok": False, "message": "Barkod algılanamadı! Lütfen barkoda biraz daha odaklanarak tekrar çekin."}), 404


@app.route("/api/ai/scan-package", methods=["POST"])
def ai_scan_package():
    """Mobil kameradan yüklenen ambalaj fotoğrafını Yapay Zeka (Gemini Vision) ile analiz eder."""
    if "file" not in request.files:
        return jsonify({"ok": False, "message": "Resim dosyası gönderilmedi!"}), 400

    file = request.files["file"]
    image_bytes = file.read()
    filename = file.filename or "package.jpg"
    ext = Path(filename).suffix.lower() or ".jpg"

    ok, msg, ai_data = ai_service.analyze_packaging_and_save_image(image_bytes, file_extension=ext)
    return jsonify({"ok": ok, "message": msg, "data": ai_data})


# ════════════════════════════════════════════════════════════════════
# ÇİFTLİK YÖNETİMİ REST API ENDPOINTS
# ════════════════════════════════════════════════════════════════════
@app.route("/api/farm/auth-check", methods=["POST"])
def farm_auth_check():
    data = request.json or {}
    pin = str(data.get("password") or data.get("pin") or "").strip()
    if pin in ("0528", "05282024"):
        return jsonify({
            "ok": True,
            "is_master": True,
            "message": "👑 Yönetici yetkilendirmesi başarılı!"
        })
    elif pin in ("2805", "28052024"):
        return jsonify({
            "ok": True,
            "is_master": False,
            "message": "Personel doğrulaması (Kısıtlı yetki, Çiftlik/Yönetici yetkisi yoktur)."
        })
    return jsonify({"ok": False, "is_master": False, "message": "Hatalı şifre!"}), 401


@app.route("/api/farm/customers", methods=["GET"])
def api_farm_customers():
    denied = enforce_permission("farm:manage", "FARM_CUSTOMERS_VIEW")
    if denied:
        return denied
    uid = get_current_user_id()
    customers = cloud_db.get_farm_customers(user_id=uid)
    return jsonify({"ok": True, "customers": customers})


@app.route("/api/farm/egg-sales", methods=["GET", "POST"])
def api_farm_egg_sales():
    denied = enforce_permission("farm:manage", "FARM_EGG_SALES_ACCESS")
    if denied:
        return denied
    uid = get_current_user_id()
    if request.method == "POST":
        data = request.json or {}
        cust = data.get("customer_name", "").strip()
        boxes = data.get("box_count")
        price = data.get("unit_price")
        s_date = data.get("sale_date")
        source = data.get("source", "Ciftlik")
        note = data.get("note")
        unit_type = data.get("unit_type", "koli")
        piece_count = data.get("piece_count")
        tot_amount = data.get("total_amount")
        idempotency_key = (data.get("idempotency_key") or "").strip()

        raw_fp = f"farm_egg|{uid}|{cust.lower()}|{boxes}|{unit_type}|{piece_count}|{price}|{tot_amount}|{s_date}|{(note or '').strip()}"
        payload_hash = hashlib.md5(raw_fp.encode("utf-8")).hexdigest()
        dedup_keys = [f"fegg_hash:{payload_hash}"]
        if idempotency_key:
            dedup_keys.append(f"fegg_key:{uid}:{idempotency_key}")

        with _sale_idempotency_lock:
            now_ts = time.time()
            expired = [k for k, v in _sale_idempotency_cache.items() if now_ts - v.get("timestamp", 0) > 8.0]
            for k in expired:
                _sale_idempotency_cache.pop(k, None)

            for dk in dedup_keys:
                if dk in _sale_idempotency_cache:
                    entry = _sale_idempotency_cache[dk]
                    if now_ts - entry.get("timestamp", 0) <= 8.0:
                        if entry.get("in_progress"):
                            return jsonify({"ok": True, "message": "İşlem kaydediliyor...", "deduplicated": True})
                        if entry.get("response"):
                            resp = dict(entry["response"])
                            resp["deduplicated"] = True
                            return jsonify(resp)

            for dk in dedup_keys:
                _sale_idempotency_cache[dk] = {"timestamp": now_ts, "in_progress": True, "response": None}

        ok, msg, sale_id = cloud_db.add_farm_egg_sale(
            customer_name=cust,
            box_count=boxes,
            unit_price=price,
            sale_date=s_date,
            source=source,
            note=note,
            user_id=uid,
            unit_type=unit_type,
            piece_count=piece_count,
            total_amount=tot_amount,
        )
        with _sale_idempotency_lock:
            if ok:
                finish_ts = time.time()
                resp_payload = {"ok": True, "message": msg, "sale_id": sale_id}
                for dk in dedup_keys:
                    _sale_idempotency_cache[dk] = {"timestamp": finish_ts, "in_progress": False, "response": resp_payload}
            else:
                for dk in dedup_keys:
                    _sale_idempotency_cache.pop(dk, None)

        if not ok:
            return jsonify({"ok": False, "message": msg}), 400
        notify_data_change(uid)
        return jsonify({"ok": True, "message": msg, "sale_id": sale_id})

    # GET
    cust = request.args.get("customer_name")
    start = request.args.get("start_date")
    end = request.args.get("end_date")
    source = request.args.get("source")
    limit = request.args.get("limit", type=int)
    include_cancelled = request.args.get("include_cancelled", "false").lower() == "true"
    sales = cloud_db.get_farm_egg_sales(
        user_id=uid,
        customer_name=cust,
        start_date=start,
        end_date=end,
        source=source,
        limit=limit,
        include_cancelled=include_cancelled,
    )
    return jsonify({"ok": True, "sales": sales})


@app.route("/api/farm/egg-sales/<int:sale_id>", methods=["DELETE"])
@app.route("/api/farm/egg-sales/<int:sale_id>/cancel", methods=["POST"])
def api_farm_delete_egg_sale(sale_id: int):
    denied = enforce_permission("farm:manage", "FARM_EGG_SALE_CANCEL")
    if denied:
        return denied
    uid = get_current_user_id()
    data = request.get_json(silent=True) or {}
    cancel_reason = (data.get("cancel_reason") or data.get("reason") or request.args.get("cancel_reason") or "").strip()
    cancel_note = (data.get("cancel_note") or data.get("note") or request.args.get("cancel_note") or "").strip()
    actor = get_current_actor()
    ok, msg = cloud_db.delete_farm_egg_sale(
        sale_id,
        user_id=uid,
        cancel_reason=cancel_reason,
        cancel_note=cancel_note,
        actor=actor,
        require_reason=True,
    )
    if ok:
        notify_data_change(uid)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/farm/feed-purchases", methods=["GET", "POST"])
def api_farm_feed_purchases():
    denied = enforce_permission("farm:manage", "FARM_FEED_PURCHASES_ACCESS")
    if denied:
        return denied
    uid = get_current_user_id()
    if request.method == "POST":
        data = request.json or {}
        bags = data.get("bag_count")
        price = data.get("unit_price", 0.0)
        total = data.get("total_amount", 0.0)
        p_date = data.get("purchase_date")
        supplier = data.get("supplier")
        note = data.get("note")
        idempotency_key = (data.get("idempotency_key") or "").strip()

        raw_fp = f"farm_feed|{uid}|{bags}|{price}|{total}|{p_date}|{(supplier or '').strip()}|{(note or '').strip()}"
        payload_hash = hashlib.md5(raw_fp.encode("utf-8")).hexdigest()
        dedup_keys = [f"ffeed_hash:{payload_hash}"]
        if idempotency_key:
            dedup_keys.append(f"ffeed_key:{uid}:{idempotency_key}")

        with _sale_idempotency_lock:
            now_ts = time.time()
            for dk in dedup_keys:
                if dk in _sale_idempotency_cache:
                    entry = _sale_idempotency_cache[dk]
                    if now_ts - entry.get("timestamp", 0) <= 8.0:
                        if entry.get("in_progress"):
                            return jsonify({"ok": True, "message": "İşlem kaydediliyor...", "deduplicated": True})
                        if entry.get("response"):
                            resp = dict(entry["response"])
                            resp["deduplicated"] = True
                            return jsonify(resp)

            for dk in dedup_keys:
                _sale_idempotency_cache[dk] = {"timestamp": now_ts, "in_progress": True, "response": None}

        ok, msg, pid = cloud_db.add_farm_feed_purchase(
            bag_count=bags,
            unit_price=price,
            total_amount=total,
            purchase_date=p_date,
            supplier=supplier,
            note=note,
            user_id=uid,
        )
        with _sale_idempotency_lock:
            if ok:
                finish_ts = time.time()
                resp_payload = {"ok": True, "message": msg, "purchase_id": pid}
                for dk in dedup_keys:
                    _sale_idempotency_cache[dk] = {"timestamp": finish_ts, "in_progress": False, "response": resp_payload}
            else:
                for dk in dedup_keys:
                    _sale_idempotency_cache.pop(dk, None)

        if not ok:
            return jsonify({"ok": False, "message": msg}), 400
        notify_data_change(uid)
        return jsonify({"ok": True, "message": msg, "purchase_id": pid})

    # GET
    start = request.args.get("start_date")
    end = request.args.get("end_date")
    limit = request.args.get("limit", type=int)
    include_cancelled = request.args.get("include_cancelled", "false").lower() == "true"
    purchases = cloud_db.get_farm_feed_purchases(
        user_id=uid,
        start_date=start,
        end_date=end,
        limit=limit,
        include_cancelled=include_cancelled,
    )
    summary = cloud_db.get_farm_feed_summary(user_id=uid)
    return jsonify({"ok": True, "purchases": purchases, "summary": summary})


@app.route("/api/farm/feed-purchases/<int:purchase_id>", methods=["DELETE"])
@app.route("/api/farm/feed-purchases/<int:purchase_id>/cancel", methods=["POST"])
def api_farm_delete_feed_purchase(purchase_id: int):
    denied = enforce_permission("farm:manage", "FARM_FEED_PURCHASE_CANCEL")
    if denied:
        return denied
    uid = get_current_user_id()
    data = request.get_json(silent=True) or {}
    cancel_reason = (data.get("cancel_reason") or data.get("reason") or request.args.get("cancel_reason") or "").strip()
    cancel_note = (data.get("cancel_note") or data.get("note") or request.args.get("cancel_note") or "").strip()
    actor = get_current_actor()
    ok, msg = cloud_db.delete_farm_feed_purchase(
        purchase_id,
        user_id=uid,
        cancel_reason=cancel_reason,
        cancel_note=cancel_note,
        actor=actor,
        require_reason=True,
    )
    if ok:
        notify_data_change(uid)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/farm/analytics", methods=["GET"])
def api_farm_analytics():
    denied = enforce_permission("farm:manage", "FARM_ANALYTICS_VIEW")
    if denied:
        return denied
    uid = get_current_user_id()
    from app.services.farm_service import FarmService
    f_svc = FarmService(cloud_db)
    cust = request.args.get("customer_name")
    period = request.args.get("period", "weekly")
    start = request.args.get("start_date")
    end = request.args.get("end_date")
    source = request.args.get("source")

    analysis = f_svc.get_egg_sales_analysis(
        customer_name=cust,
        period=period,
        start_date=start,
        end_date=end,
        source=source,
        user_id=uid,
    )
    return jsonify({"ok": True, "data": analysis})


def _background_sync_loop():
    import time
    import urllib.request
    logger.info("Firebase 7/24 Arka Plan Otomatik Senkronizasyon ve Keep-Alive Servisi başlatıldı.")
    # Sunucu ilk açılışında tek seferlik initial hydration (verileri buluttan SQLite'a çekme)
    try:
        cloud_db.ensure_initial_hydration()
    except Exception as exc:
        logger.warning(f"Sunucu açılışı initial hydration uyarısı: {exc}")

    last_self_ping = time.time() - 150
    while True:
        try:
            time.sleep(25)
            # Kopmuş veya ardışık hata veren Firebase gRPC bağlantısını otomatik iyileştir
            cloud_db.check_firebase_health()
            cloud_db.push_offline_data_to_firebase()

            # Render ücretsiz sürümde sunucunun uykuya dalmasını önlemek için kendi dış URL'sine 3 dakikada bir ping at
            now_ts = time.time()
            target_url = os.environ.get("KEEP_ALIVE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or _detected_external_url
            if target_url and (now_ts - last_self_ping >= 180):
                last_self_ping = now_ts
                try:
                    ping_url = f"{target_url.rstrip('/')}/ping"
                    req = urllib.request.Request(
                        ping_url,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) KeepAlive/1.0"},
                    )
                    with urllib.request.urlopen(req, timeout=10) as _:
                        pass
                except Exception as ping_err:
                    logger.debug(f"Self keep-alive ping uyarısı: {ping_err}")
        except Exception as exc:
            logger.debug(f"Arka plan senkronizasyon uyarısı: {exc}")


@app.route("/api/web-orders", methods=["GET"])
def api_get_web_orders():
    """Gallus Mama web sitesinden gelen siparişleri, puan durumlarını ve bülten maillerini getirir."""
    try:
        data = cloud_db.sync_and_get_web_orders_and_subscribers()
        return jsonify({
            "success": True,
            "orders": data.get("orders", []),
            "subscribers": data.get("subscribers", []),
            "subscriberDetails": data.get("subscriberDetails", []),
            "members": data.get("members", [])
        })
    except Exception as exc:
        logger.error(f"Web siparişleri alınırken hata: {exc}")
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/web-orders/approve", methods=["POST"])
def api_approve_web_order():
    """Web siparişini onaylar ve müşterinin (%1 * 100) puanını hesabında aktif hale getirir."""
    try:
        body = request.get_json(silent=True) or {}
        order_id = str(body.get("orderId") or body.get("id") or "").strip()
        ok, msg = cloud_db.approve_web_order_points(order_id)
        if ok:
            return jsonify({"success": True, "message": msg})
        return jsonify({"success": False, "error": msg}), 400
    except Exception as exc:
        logger.error(f"Web siparişi onaylama hatası: {exc}")
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/newsletter-subscribers", methods=["GET"])
def api_get_newsletter_subscribers():
    """Bültene abone olan ve üye olan tüm e-postaları toplu kopyalama için döndürür."""
    try:
        data = cloud_db.sync_and_get_web_orders_and_subscribers()
        return jsonify({
            "success": True,
            "subscribers": data.get("subscribers", []),
            "subscriberDetails": data.get("subscriberDetails", []),
            "count": len(data.get("subscribers", []))
        })
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/push/vapid-public-key", methods=["GET"])
def api_push_vapid_public_key():
    keys = get_vapid_keys()
    return jsonify({"ok": True, "public_key": keys["public_key"]})


@app.route("/api/push/status", methods=["GET"])
def api_push_status():
    from app.services.push_service import get_push_status_info

    user_id = get_current_user_id()
    return jsonify(get_push_status_info(user_id=user_id))


@app.route("/api/push/subscribe", methods=["POST"])
def api_push_subscribe():
    user_id = get_current_user_id() or 1
    data = request.get_json(silent=True) or {}
    subscription = data.get("subscription") or data
    device_label = str(data.get("device_label") or request.headers.get("User-Agent") or "")
    ok, msg = save_subscription(subscription, user_id=user_id, device_label=device_label)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/push/unsubscribe", methods=["POST"])
def api_push_unsubscribe():
    data = request.get_json(silent=True) or {}
    endpoint = str(data.get("endpoint") or "").strip()
    removed = remove_subscription(endpoint)
    return jsonify({"ok": True, "removed": removed})


@app.route("/api/push/test", methods=["POST"])
def api_push_test():
    user_id = get_current_user_id()
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "🔔 Bildirim Testi Başarılı!").strip()[:160]
    body = str(data.get("body") or "Artık POS'tan her satış yapıldığında telefonunuza anında bildirim gelecek.").strip()[:500]
    tag = str(data.get("tag") or "pos-test").strip()[:60]
    event_id = str(data.get("event_id") or "").strip() or None
    result = send_push_to_all(
        title=title,
        body=body,
        url=str(data.get("url") or "/"),
        tag=tag,
        user_id=user_id,
        event_id=event_id,
    )
    return jsonify({"ok": result.get("sent", 0) > 0, **result})


@app.route("/api/reports/hourly-operations", methods=["GET"])
def get_hourly_operations_route():
    """Patron paneli için günün saatlik tüm işlem dökümünü döner (0 video trafiği, hafif JSON)."""
    denied = enforce_permission("report:view", "HOURLY_OPERATIONS_VIEW")
    if denied:
        return denied
    user_id = get_current_user_id()
    b_date = (request.args.get("date") or get_turkey_now_str("%Y-%m-%d")).strip()[:10]
    report = cloud_db.get_hourly_operations(business_date=b_date, user_id=user_id)
    return jsonify({"ok": True, "report": report})


@app.route("/api/reports/day-shifts-summary", methods=["GET"])
def get_day_shifts_summary_route():
    """Satış Raporları için yan yana 3 tablolu (Öğle Sonu | Gün Sonu | Tüm Günün Özeti & Ürün Satışları) raporu döner."""
    denied = enforce_permission("report:view", "DAY_SHIFTS_SUMMARY_VIEW")
    if denied:
        return denied
    user_id = get_current_user_id()
    b_date = (request.args.get("date") or get_turkey_now_str("%Y-%m-%d")).strip()[:10]
    report = cloud_db.get_day_shifts_report(business_date=b_date, user_id=user_id)
    return jsonify({"ok": True, "report": report})


@app.route("/api/camera/drive-config", methods=["GET", "POST"])
def handle_camera_drive_config():
    """Tapo C200 Google Drive klasör linkini Firestore/yerel ayarlarda saklar (Render üzerinden video geçirmez)."""
    denied = enforce_permission("report:view", "CAMERA_DRIVE_CONFIG")
    if denied:
        return denied
    user_id = get_current_user_id()
    cfg_file = DATA_DIR / "camera_drive_config.json"

    if request.method == "POST":
        data = request.json or {}
        drive_url = str(data.get("drive_folder_url") or "").strip()
        camera_name = str(data.get("camera_name") or "Tapo C200").strip()[:60]
        if drive_url and not drive_url.startswith(("https://drive.google.com", "https://docs.google.com")):
            return jsonify({"ok": False, "message": "Lütfen geçerli bir Google Drive klasör linki (https://drive.google.com/...) giriniz!"}), 400
        payload = {
            "drive_folder_url": drive_url,
            "camera_name": camera_name,
            "updated_at": get_turkey_now_str(),
        }
        try:
            cfg_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        cloud_db._sync_doc_to_cloud("system_settings", f"camera_drive_u{user_id}", payload)
        return jsonify({"ok": True, "message": "✅ Google Drive kamera klasörü kaydedildi (Render trafiğini harcamaz).", "config": payload})

    cfg = {"drive_folder_url": "", "camera_name": "Tapo C200"}
    if cfg_file.exists():
        try:
            cfg.update(json.loads(cfg_file.read_text(encoding="utf-8")))
        except Exception:
            pass
    elif cloud_db.ensure_firebase() and cloud_db.firestore_db:
        try:
            snap = cloud_db.firestore_db.collection("system_settings").document(f"camera_drive_u{user_id}").get()
            if snap.exists:
                cfg.update(snap.to_dict() or {})
        except Exception:
            pass
    return jsonify({"ok": True, "config": cfg})


from app.web.desktop_api import create_desktop_blueprint

_desktop_bp = create_desktop_blueprint(
    cloud_db=cloud_db,
    get_current_user_id=get_current_user_id,
    get_current_actor=get_current_actor,
    enforce_permission=enforce_permission,
    notify_data_change=notify_data_change,
    get_client_ip=get_client_ip,
)
app.register_blueprint(_desktop_bp)
from app.web.reporting_api import create_reporting_blueprint

app.register_blueprint(create_reporting_blueprint(
    cloud_db, get_current_user_id, enforce_permission, forecast_service, ai_service,
))


# ════════════════════════════════════════════════════════════════════
# TAPO TC71 YEREL GÜVENLİK KAMERASI, FİŞ EŞLEŞTİRME & RAF HIRSIZLIK KORUMASI
# ════════════════════════════════════════════════════════════════════
try:
    from app.services.tapo_camera_service import TapoGuardianEngine
except ImportError:
    TapoGuardianEngine = None  # type: ignore


def _handle_tapo_theft_alert(alert_ev: Dict[str, Any]) -> None:
    try:
        ops_svc = getattr(_desktop_bp, "ops_service", None)
        if ops_svc is not None:
            kind = str(alert_ev.get("kind") or "")
            if kind == "system_started":
                ops_svc.dispatch_event_notification(
                    event_type="system_started",
                    title="🟢 Sistem / Uygulama Açıldı",
                    body=alert_ev.get("summary") or "Mağaza bilgisayarı ve uygulama açıldı.",
                    url="/?open=camera-security",
                    tag=f"sys-open-{alert_ev.get('id', 'boot')}",
                    event_uuid=f"sys-open:{alert_ev.get('event_uuid') or alert_ev.get('id')}",
                    async_send=True,
                )
                return

            is_unpaid_exit = kind == "unpaid_exit_alarm"
            is_stolen = kind == "product_stolen_alarm"
            if not is_unpaid_exit:
                ops_svc.record_ai_product_movement(
                    {
                        "event_uuid": alert_ev.get("event_uuid"),
                        "occurred_at": alert_ev.get("occurred_at"),
                        "camera_id": alert_ev.get("camera_model") or "tapo-tc71",
                        "shelf_zone_id": alert_ev.get("shelf_name") or alert_ev.get("shelf_id") or "raf-mama-ana",
                        "movement_type": "product_taken_from_shelf",
                        "confidence_score": float(alert_ev.get("confidence_score") or 0.90),
                        "pre_event_video_ref": alert_ev.get("before_snapshot_rel"),
                        "post_event_video_ref": alert_ev.get("clip_rel") or alert_ev.get("snapshot_rel") or alert_ev.get("after_snapshot_rel"),
                        "sale_match_status": "unmatched",
                    }
                )
            ev_type = "product_stolen_alarm" if is_stolen else ("unpaid_exit_alarm" if is_unpaid_exit else "shelf_theft_alert")
            ev_title = (
                f"🚨 BİP BİP BİP! Ürün Çalındı / Hırsızlık Alarmı ({alert_ev.get('camera_model') or 'Tapo TC71'})"
                if is_stolen
                else (
                    f"🚨 BİP BİP! Fişsiz / Ödemesiz Çıkış ({alert_ev.get('camera_model') or 'Tapo TC71'})"
                    if is_unpaid_exit
                    else f"🚨 Hırsızlık / Fişsiz Çıkış Uyarısı ({alert_ev.get('camera_model') or 'Tapo TC71'})"
                )
            )
            ops_svc.dispatch_event_notification(
                event_type=ev_type,
                title=ev_title,
                body=alert_ev.get("summary") or "Raftan ürün eksilmesi algılandı, müşteri çıkışından sonraki 5 dk içinde fiş kesilmedi!",
                url="/?open=camera-security",
                tag=f"tapo-theft-{alert_ev.get('id', 'alert')}",
                event_uuid=f"tapo-theft:{alert_ev.get('event_uuid') or alert_ev.get('id')}",
                async_send=True,
            )
    except Exception as exc:
        logger.warning("Tapo hırsızlık bildirimi gönderme uyarısı: %s", exc)


_tapo_guardian = TapoGuardianEngine(on_theft_alert=_handle_tapo_theft_alert) if TapoGuardianEngine is not None else None
@app.route("/api/camera/status", methods=["GET"])
def api_tapo_camera_status():
    denied = enforce_permission("report:view", "TAPO_CAMERA_STATUS")
    if denied:
        return denied
    return jsonify(_tapo_guardian.get_status())


@app.route("/api/camera/config", methods=["GET", "POST"])
def api_tapo_camera_config():
    denied = enforce_permission("report:view", "TAPO_CAMERA_CONFIG")
    if denied:
        return denied
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        ok, msg, cfg = _tapo_guardian.update_config(data)
        return jsonify({"ok": ok, "message": msg, "config": cfg, "status": _tapo_guardian.get_status()}), (200 if ok else 400)
    return jsonify({"ok": True, "config": _tapo_guardian.get_public_config(), "status": _tapo_guardian.get_status()})


@app.route("/api/camera/test", methods=["POST"])
def api_tapo_camera_test():
    denied = enforce_permission("report:view", "TAPO_CAMERA_TEST")
    if denied:
        return denied
    data = request.get_json(silent=True) or {}
    ok, msg, jpg = _tapo_guardian.test_connection_and_snapshot(data)
    return jsonify({"ok": ok, "message": msg, "has_snapshot": bool(jpg), "status": _tapo_guardian.get_status()}), (200 if ok else 400)


@app.route("/api/camera/snapshot", methods=["GET"])
def api_tapo_camera_snapshot():
    denied = enforce_permission("report:view", "TAPO_CAMERA_SNAPSHOT")
    if denied:
        return denied
    jpg = _tapo_guardian.get_latest_snapshot()
    if not jpg:
        return jsonify({"ok": False, "message": "Henüz kamera görüntüsü alınamadı."}), 404
    return Response(jpg, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@app.route("/api/camera/events", methods=["GET"])
def api_tapo_camera_events():
    denied = enforce_permission("report:view", "TAPO_CAMERA_EVENTS")
    if denied:
        return denied
    limit = request.args.get("limit", default=60, type=int)
    dt = request.args.get("date")
    return jsonify({
        "ok": True,
        "events": _tapo_guardian.list_events(limit=limit, date_filter=dt),
        "status": _tapo_guardian.get_status(),
    })


@app.route("/api/camera/media/<path:rel_path>", methods=["GET"])
def api_tapo_camera_media(rel_path: str):
    denied = enforce_permission("report:view", "TAPO_CAMERA_MEDIA")
    if denied:
        return denied
    base_dir = _tapo_guardian.storage_dir.resolve()
    target = (base_dir / rel_path).resolve()
    if not str(target).startswith(str(base_dir)) or not target.is_file():
        return jsonify({"ok": False, "message": "Kayıt dosyası bulunamadı."}), 404
    return send_from_directory(str(target.parent), target.name)


@app.route("/api/camera/stats", methods=["GET"])
def api_tapo_camera_stats():
    denied = enforce_permission("report:view", "TAPO_CAMERA_STATS")
    if denied:
        return denied
    dt = request.args.get("date")
    return jsonify(_tapo_guardian.get_daily_stats(date_filter=dt))


@app.route("/api/camera/staff/capture", methods=["POST"])
def api_tapo_camera_staff_capture():
    if not session.get("user_id") and not request.headers.get("X-Device-Id"):
        denied = enforce_permission("sale:create", "TAPO_CAMERA_STAFF_CAPTURE")
        if denied:
            return denied
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    role = str(data.get("role") or "personel").strip()
    ok, msg, prof = _tapo_guardian.capture_staff_sample_from_live(name=name, role=role)
    return jsonify({"ok": ok, "message": msg, "staff": prof}), (200 if ok else 400)


@app.route("/api/camera/staff", methods=["GET", "POST"])
def api_tapo_camera_staff():
    denied = enforce_permission("report:view", "TAPO_CAMERA_STAFF")
    if denied:
        return denied
    if request.method == "POST":
        import base64
        data = request.get_json(silent=True) or {}
        name = str(data.get("name") or "").strip()
        role = str(data.get("role") or "personel").strip()
        if not name:
            return jsonify({"ok": False, "message": "Çalışan adı gerekli."}), 400
        if data.get("track_id") is not None:
            ok, msg, prof = _tapo_guardian.enroll_staff_from_track(name=name, track_id=int(data["track_id"]), role=role)
            return jsonify({"ok": ok, "message": msg, "staff": prof}), (200 if ok else 400)
        if data.get("image_base64"):
            try:
                raw_b = base64.b64decode(str(data["image_base64"]).split(",")[-1])
                ok, msg, prof = _tapo_guardian.enroll_staff_from_jpeg(name=name, jpeg_bytes=raw_b, role=role)
                return jsonify({"ok": ok, "message": msg, "staff": prof}), (200 if ok else 400)
            except Exception as exc:
                return jsonify({"ok": False, "message": f"Görsel okunamadı: {exc}"}), 400
        jpg = _tapo_guardian.get_latest_snapshot()
        if not jpg:
            return jsonify({"ok": False, "message": "Kayıt için canlı kamera görüntüsü veya image_base64 gerekli."}), 400
        ok, msg, prof = _tapo_guardian.enroll_staff_from_jpeg(name=name, jpeg_bytes=jpg, role=role)
        return jsonify({"ok": ok, "message": msg, "staff": prof}), (200 if ok else 400)
    return jsonify({"ok": True, "staff": _tapo_guardian.list_staff()})


@app.route("/api/camera/staff/<staff_id>", methods=["DELETE"])
def api_tapo_camera_staff_delete(staff_id: str):
    denied = enforce_permission("report:view", "TAPO_CAMERA_STAFF_DELETE")
    if denied:
        return denied
    deleted = _tapo_guardian.delete_staff(staff_id)
    return jsonify({"ok": deleted}), (200 if deleted else 404)


@app.route("/api/camera/customer-profiles", methods=["GET"])
def api_tapo_customer_profiles():
    denied = enforce_permission("report:view", "TAPO_CUSTOMER_PROFILES")
    if denied:
        return denied
    limit = request.args.get("limit", default=80, type=int)
    return jsonify({"ok": True, "profiles": _tapo_guardian.list_customer_profiles(limit=limit)})


@app.route("/api/camera/top-customers", methods=["GET"])
def api_tapo_top_customers():
    denied = enforce_permission("report:view", "TAPO_TOP_CUSTOMERS")
    if denied:
        return denied
    limit = request.args.get("limit", default=20, type=int)
    return jsonify({"ok": True, "top_customers": _tapo_guardian.list_top_customers(limit=limit)})


@app.route("/api/camera/alarm/stop", methods=["POST"])
def api_tapo_alarm_stop():
    if not session.get("user_id") and not request.headers.get("X-Device-Id"):
        denied = enforce_permission("sale:create", "TAPO_ALARM_STOP")
        if denied:
            return denied
    data = request.get_json(silent=True) or {}
    return jsonify(_tapo_guardian.stop_continuous_alarm(resolved_by=str(data.get("resolved_by") or "Çalışan")))


@app.route("/api/camera/clean-reference", methods=["POST"])
def api_tapo_clean_reference():
    denied = enforce_permission("report:view", "TAPO_CLEAN_REFERENCE")
    if denied:
        return denied
    return jsonify(_tapo_guardian.capture_clean_reference())


@app.route("/api/camera/screenshot", methods=["POST"])
def api_tapo_manual_screenshot():
    if not session.get("user_id") and not request.headers.get("X-Device-Id"):
        denied = enforce_permission("sale:create", "TAPO_MANUAL_SS")
        if denied:
            return denied
    data = request.get_json(silent=True) or {}
    ss = _tapo_guardian.capture_evidence_screenshots(
        label=str(data.get("label") or "MANUEL SS"),
        customer_label=str(data.get("customer_label") or "Kasiyer Kaydi"),
        shelf_name=str(data.get("shelf_name") or "Magaza"),
    )
    return jsonify({"ok": bool(ss.get("annotated_rel")), **ss})


@app.route("/api/camera/pos-prompts", methods=["GET"])
def api_tapo_pos_prompts():
    # Kasiyer POS ekranı canlı yoklama uç noktası (giriş yapmış her POS kullanıcısı erişebilir)
    if not session.get("user_id") and not request.headers.get("X-Device-Id"):
        denied = enforce_permission("sale:create", "TAPO_POS_PROMPTS")
        if denied:
            return denied
    inc = request.args.get("all", default="0") == "1"
    st = _tapo_guardian.get_daily_stats()
    return jsonify({
        "ok": True,
        "prompts": _tapo_guardian.get_pos_prompts(include_resolved=inc),
        "stats": st,
        "continuous_alarm_active": bool(st.get("continuous_alarm_active")),
        "continuous_alarm_reason": st.get("continuous_alarm_reason") or "",
    })


@app.route("/api/camera/pos-prompts/resolve", methods=["POST"])
def api_tapo_pos_prompts_resolve():
    if not session.get("user_id") and not request.headers.get("X-Device-Id"):
        denied = enforce_permission("sale:create", "TAPO_POS_PROMPTS_RESOLVE")
        if denied:
            return denied
    data = request.get_json(silent=True) or {}
    res = _tapo_guardian.resolve_pos_prompt(
        prompt_id=str(data.get("prompt_id") or ""),
        decision=str(data.get("decision") or "dismiss"),
        note=str(data.get("note") or ""),
    )
    return jsonify(res), (200 if res.get("ok") else 404)


@app.route("/api/camera/auto-discover", methods=["POST"])
def api_tapo_auto_discover():
    denied = enforce_permission("report:view", "TAPO_AUTO_DISCOVER")
    if denied:
        return denied
    return jsonify(_tapo_guardian.discover_scene_now())


@app.route("/api/camera/recalibrate", methods=["POST"])
def api_tapo_camera_recalibrate():
    denied = enforce_permission("report:view", "TAPO_CAMERA_RECALIBRATE")
    if denied:
        return denied
    return jsonify(_tapo_guardian.recalibrate_ptz())


@app.route("/api/camera/beep-test", methods=["POST"])
def api_tapo_camera_beep_test():
    denied = enforce_permission("report:view", "TAPO_CAMERA_BEEP_TEST")
    if denied:
        return denied
    from app.services.tapo_camera_service import trigger_bip_bip_alarm
    ok = trigger_bip_bip_alarm(repeat=2)
    return jsonify({"ok": ok, "message": "Bip-bip alarm testi tetiklendi."})


@app.route("/api/camera/system-opened", methods=["POST"])
def api_tapo_system_opened():
    denied = enforce_permission("report:view", "TAPO_SYSTEM_OPENED")
    if denied:
        return denied
    data = request.get_json(silent=True) or {}
    ev = _tapo_guardian.record_system_opened(
        opened_at=data.get("opened_at"),
        device_name=str(data.get("device_name") or "Mağaza PC"),
    )
    return jsonify({"ok": True, "event": ev})


@app.route("/api/camera/simulate-shelf-event", methods=["POST"])
def api_tapo_simulate_shelf_event():
    denied = enforce_permission("report:view", "TAPO_CAMERA_SIMULATE")
    if denied:
        return denied
    data = request.get_json(silent=True) or {}
    act = str(data.get("action") or "pickup")
    if act == "pickup":
        ev = _tapo_guardian.register_shelf_depletion(
            shelf_id=str(data.get("shelf_id") or "raf-mama-ana"),
            shelf_name=str(data.get("shelf_name") or "Ana Mama & Ürün Rafı"),
            depletion_score=float(data.get("depletion_score") or 24.5),
        )
        return jsonify({"ok": True, "message": "📦 Raf ürün alımı kaydı oluşturuldu (müşteri çıkışı bekleniyor).", "event": ev})
    if act == "exit":
        cnt = _tapo_guardian.register_customer_exit()
        return jsonify({"ok": True, "message": f"🚪 Müşteri çıkışı işlendi ({cnt} raf kaydı için 5 dk sayaç başladı).", "transitioned": cnt})
    if act == "evaluate":
        alerts = _tapo_guardian.evaluate_pending_pickups()
        return jsonify({"ok": True, "alerts_triggered": len(alerts), "alerts": alerts})
    return jsonify({"ok": False, "message": "Geçersiz aksiyon."}), 400


_bg_sync_started = False
_bg_sync_lock = threading.Lock()

def start_background_sync_if_needed():
    global _bg_sync_started
    if os.environ.get("GALLUS_DISABLE_FIREBASE_AUTO_INIT") == "1":
        return
    with _bg_sync_lock:
        if not _bg_sync_started:
            _bg_sync_started = True
            t_sync = threading.Thread(target=_background_sync_loop, daemon=True)
            t_sync.start()
            logger.info("Firebase 7/24 Arka Plan Otomatik Senkronizasyon Servisi başlatıldı.")

start_background_sync_if_needed()

def run_web_server_in_thread(host: str = "0.0.0.0", port: Optional[int] = None) -> list:
    """Flask Web sunucusunu HTTP (Port 5000) ve HTTPS (Port 5001) modlarında çalıştırır."""
    server_port = port or int(os.environ.get("PORT", 5000))
    cert_path = DATA_DIR / "cert.pem"
    key_path = DATA_DIR / "key.pem"

    threads = []

    # 0. Arka Plan Firebase Otomatik Senkronizasyon Servisi
    start_background_sync_if_needed()

    # 1. Standart HTTP Sunucusu (Port 5000 - PC ve Mobil için Kolay Erişim)
    t_http = threading.Thread(
        target=lambda: app.run(host=host, port=server_port, debug=False, use_reloader=False, threaded=True),
        daemon=True,
    )
    t_http.start()
    threads.append(t_http)
    logger.info(f"7/24 Mobil Web Sunucusu (HTTP) çalışıyor: http://{get_local_ip()}:{server_port}")

    # 2. Opsiyonel HTTPS Sunucusu (Port 5001 - Mobil Canlı Kamera & PWA için)
    if cert_path.exists() and key_path.exists():
        try:
            ssl_port = server_port + 1
            ssl_ctx = (str(cert_path), str(key_path))
            t_https = threading.Thread(
                target=lambda: app.run(host=host, port=ssl_port, ssl_context=ssl_ctx, debug=False, use_reloader=False, threaded=True),
                daemon=True,
            )
            t_https.start()
            threads.append(t_https)
            logger.info(f"7/24 Mobil Web Sunucusu (HTTPS) çalışıyor: https://{get_local_ip()}:{ssl_port}")
        except Exception as exc:
            logger.warning(f"HTTPS sunucusu başlatılamadı: {exc}")


    return threads


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
