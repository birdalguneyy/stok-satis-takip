"""Gallus Mama POS — Yerel Doğrudan Firebase + Flask Arka Uç Sunucusu (127.0.0.1).

Render bulut sunucusu uyuduğunda, askıya alındığında (suspended) veya erişilemediğinde
bilgisayarda doğrudan Firebase bağlantısı varsa masaüstü uygulamasının kesintisiz
çalışmasını sağlar. Yalnızca yerel loopback (127.0.0.1) üzerinde dinler.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def _grant_windows_users_modify(target: Path) -> None:
    """Windows'ta tüm yerel kullanıcıların ortak klasöre/SQLite dosyasına yazabilmesi için Modify izni verir."""
    if os.name != "nt":
        return
    try:
        import subprocess

        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["icacls", str(target), "/grant", "*S-1-5-32-545:(OI)(CI)M", "/T", "/C", "/Q"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            creationflags=flags,
            check=False,
        )
    except Exception:
        pass


def _is_sqlite_dir_writable(target: Path) -> bool:
    """Klasörün ve mevcut stok_satis.db (-wal/-shm) dosyalarının gerçekten yazılabilir olduğunu doğrular."""
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        for fname in ("stok_satis.db", "stok_satis.db-wal", "stok_satis.db-shm"):
            fp = target / fname
            if fp.exists():
                with fp.open("r+b"):
                    pass
        return True
    except OSError:
        return False


def _resolve_shared_data_dir(explicit: str = "") -> Path:
    if explicit and explicit.strip():
        target = Path(explicit.strip()).resolve()
        target.mkdir(parents=True, exist_ok=True)
        return target
    program_data = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Gallus Mama POS" / "local_backend_data"
    try:
        program_data.mkdir(parents=True, exist_ok=True)
        _grant_windows_users_modify(program_data.parent)
        if _is_sqlite_dir_writable(program_data):
            return program_data
    except OSError:
        pass
    fallback = Path(os.environ.get("APPDATA", str(Path.home()))) / "Gallus Mama POS" / "local_backend_data"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _is_port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        try:
            s.bind((host, port))
            return False
        except OSError:
            return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Gallus Mama POS Local Firebase Backend")
    parser.add_argument("--port", type=int, default=18431)
    parser.add_argument("--data-dir", type=str, default="")
    args = parser.parse_args()

    host = "127.0.0.1"
    port = int(args.port)

    if _is_port_in_use(host, port):
        sys.stdout.write(f"GALLUS_LOCAL_BACKEND_ALREADY_RUNNING:{port}\n")
        sys.stdout.flush()
        return

    data_dir = _resolve_shared_data_dir(args.data_dir)
    os.environ["GALLUS_DATA_DIR"] = str(data_dir)
    os.environ.setdefault("APP_ENV", "production")
    os.environ.setdefault("TZ", "Europe/Istanbul")

    from werkzeug.serving import make_server

    from app.web.web_server import app, cloud_db

    # Ensure non-reusable socket bind for single-instance multi-user Windows safety
    try:
        srv = make_server(host, port, app, threaded=True)
    except OSError:
        sys.stdout.write(f"GALLUS_LOCAL_BACKEND_ALREADY_RUNNING:{port}\n")
        sys.stdout.flush()
        return

    has_firebase = False
    try:
        has_firebase = bool(cloud_db.ensure_firebase())
    except Exception:
        has_firebase = False

    _grant_windows_users_modify(data_dir)

    if has_firebase:
        def _hydrate() -> None:
            try:
                cloud_db.ensure_initial_hydration()
            except Exception:
                pass

        threading.Thread(target=_hydrate, name="GallusLocalHydration", daemon=True).start()

    sys.stdout.write(f"GALLUS_LOCAL_BACKEND_READY:{port}:firebase={'1' if has_firebase else '0'}\n")
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
