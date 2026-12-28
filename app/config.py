import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Türkiye Saati (UTC+3) - Türkiye kalıcı olarak UTC+3 kullanmaktadır
TURKEY_TZ = timezone(timedelta(hours=3))


def get_turkey_now() -> datetime:
    """Türkiye yerel saatini (UTC+3) datetime nesnesi olarak döndürür."""
    return datetime.now(TURKEY_TZ)


def get_turkey_now_str(fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Türkiye yerel saatini (UTC+3) string olarak döndürür."""
    return datetime.now(TURKEY_TZ).strftime(fmt)


APP_NAME = "Gallus Mama — Stok & Satış Takip"
APP_VERSION = "1.0.6"


def get_app_env() -> str:
    """Çalışma ortamını kesin olarak ayırır: 'test' | 'development' | 'production'."""
    explicit = os.getenv("APP_ENV", "").strip().lower()
    if (
        explicit in ("test", "testing")
        or os.getenv("TESTING", "").strip() == "1"
        or os.getenv("GALLUS_DISABLE_REAL_PUSH", "").strip() == "1"
        or os.getenv("GALLUS_DISABLE_FIREBASE_AUTO_INIT", "").strip() == "1"
        or "PYTEST_CURRENT_TEST" in os.environ
    ):
        return "test"

    argv_joined = " ".join(str(a).lower() for a in (sys.argv or []))
    if "unittest" in argv_joined or "pytest" in argv_joined or "\\tests\\" in argv_joined or "/tests/" in argv_joined:
        return "test"

    if explicit in ("development", "dev"):
        return "development"

    if explicit in ("production", "prod") or os.getenv("RENDER") or os.getenv("RENDER_EXTERNAL_URL"):
        return "production"

    return "production"


def is_test_environment() -> bool:
    return get_app_env() == "test"


def is_real_push_allowed() -> bool:
    """Otomatik testlerde ve (izin verilmedikçe) development ortamında gerçek cihaz bildirimlerini engeller."""
    env = get_app_env()
    if env == "test":
        return False
    if env == "development":
        return os.getenv("GALLUS_ALLOW_DEV_PUSH", "").strip() == "1"
    return True


def get_git_commit() -> str:
    """Render veya yerel .git üzerinden aktif commit hash değerini hızlıca okur (sıfır dış çağrı)."""
    for env_key in ("RENDER_GIT_COMMIT", "GIT_COMMIT", "COMMIT_SHA"):
        val = os.getenv(env_key, "").strip()
        if val:
            return val
    try:
        git_dir = Path(__file__).resolve().parent.parent / ".git"
        head_file = git_dir / "HEAD"
        if head_file.exists():
            head = head_file.read_text(encoding="utf-8").strip()
            if head.startswith("ref: "):
                ref_path = git_dir / head[5:].strip()
                if ref_path.exists():
                    return ref_path.read_text(encoding="utf-8").strip()
            elif len(head) >= 7:
                return head
    except Exception:
        pass
    return ""

_explicit_data_dir = os.getenv("GALLUS_DATA_DIR", "").strip()
if _explicit_data_dir:
    DATA_DIR = Path(_explicit_data_dir)
elif getattr(sys, "frozen", False):
    # PyInstaller executable mode: save persistent database in %APPDATA%\StokSatisTakip
    app_data_root = Path(os.getenv("APPDATA", Path.home())) / "StokSatisTakip"
    DATA_DIR = app_data_root / "data"
else:
    # Development mode
    BASE_DIR = Path(__file__).resolve().parent.parent
    DATA_DIR = BASE_DIR / "data"

DB_NAME = os.getenv("SQLITE_DB_NAME", "stok_satis.db")
DB_PATH = DATA_DIR / DB_NAME


DEFAULT_CRITICAL_STOCK = 5
CURRENCY_SYMBOL = "₺"
WINDOW_MIN_WIDTH = 1100
WINDOW_MIN_HEIGHT = 700
TOAST_DURATION_MS = 3000

# Sistem Giriş Güvenlik Kilidi PIN Kodu (Yetkisiz internet erişimini ve botları engellemek için)
GATE_PIN = os.getenv("GATE_PIN", "2805")
# Çalışan (Kasiyer) Giriş PIN Kodu (Sadece satış girişi ve bugünün temel ekranları)
STAFF_PIN = os.getenv("STAFF_PIN", "1234")

# Finansal tutar güvenlik eşikleri (TL)
HIGH_AMOUNT_WARNING_THRESHOLD = float(os.getenv("HIGH_AMOUNT_WARNING_THRESHOLD", "50000"))
MAX_ALLOWED_SINGLE_AMOUNT = float(os.getenv("MAX_ALLOWED_SINGLE_AMOUNT", "10000000"))
