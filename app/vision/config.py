"""Çoklu kamera yapılandırması ve tüm Windows kullanıcıları için makine kapsamlı DPAPI şifreleme."""

from __future__ import annotations

import ctypes
import json
import re
import threading
import urllib.parse
from ctypes import wintypes
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_STORAGE_DIR = Path(r"E:\MamaVideo\GallusCamera")
DEFAULT_RETENTION_DAYS = 3

_LAN_HOST_RE = re.compile(
    r"^(192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|127\.0\.0\.1|localhost|[a-z0-9.-]+\.local)$",
    re.IGNORECASE,
)
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")


def _dpapi_transform(data: bytes, *, decrypt: bool) -> bytes:
    """Windows DPAPI ile makine kapsamlı (LOCAL_MACHINE) şifreleme / çözme.

    Tüm yerel Windows kullanıcı profilleri aynı şifreli veriyi çözebilir.
    CRYPTPROTECT_UI_FORBIDDEN = 0x1, CRYPTPROTECT_LOCAL_MACHINE = 0x4 -> 0x5.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("DPAPI verisi bytes olmalıdır.")
    raw = bytes(data)

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    if raw:
        buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
        blob_in = _DataBlob(len(raw), buf)
    else:
        buf = (ctypes.c_ubyte * 1)()
        blob_in = _DataBlob(0, buf)
    blob_out = _DataBlob()

    crypt32 = ctypes.WinDLL("Crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("Kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p

    if decrypt:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out)
        )
    else:
        ok = crypt32.CryptProtectData(
            ctypes.byref(blob_in), None, None, None, None, 0x5, ctypes.byref(blob_out)
        )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def machine_dpapi_seal(data: bytes) -> bytes:
    """Bayt verisini makine kapsamlı DPAPI (CRYPTPROTECT_LOCAL_MACHINE) ile şifreler."""
    return _dpapi_transform(data, decrypt=False)


def machine_dpapi_unseal(data: bytes) -> bytes:
    """Makine kapsamlı DPAPI ile şifrelenmiş bayt verisini çözer."""
    return _dpapi_transform(data, decrypt=True)


def is_valid_lan_host(host: str) -> bool:
    return bool(_LAN_HOST_RE.match(str(host or "").strip()))


def build_rtsp_url(
    *,
    host: str,
    username: str = "",
    password: str = "",
    rtsp_port: int = 554,
    stream_path: str = "/stream2",
) -> str:
    clean_host = str(host or "").strip()
    if not is_valid_lan_host(clean_host):
        raise ValueError("Güvenlik politikası: kamera RTSP adresi yalnızca yerel ağ (LAN) olabilir.")
    port = max(1, min(65535, int(rtsp_port or 554)))
    path = "/" + str(stream_path or "/stream2").strip().lstrip("/")
    user_enc = urllib.parse.quote(str(username or "").strip(), safe="")
    pass_enc = urllib.parse.quote(str(password or ""), safe="")
    auth = f"{user_enc}:{pass_enc}@" if user_enc else ""
    return f"rtsp://{auth}{clean_host}:{port}{path}"


@dataclass
class CameraSpec:
    camera_id: str
    name: str
    location: str = "Mağaza İçi"
    host: str = ""
    rtsp_port: int = 554
    record_stream: str = "/stream1"
    analysis_stream: str = "/stream2"
    enabled: bool = True
    zones: Dict[str, Any] = field(default_factory=dict)
    entry_line: Optional[Dict[str, Any]] = None

    def to_public_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CameraSpec":
        cid = str(data.get("camera_id") or "cam_main").strip()
        if not _SAFE_ID_RE.match(cid):
            raise ValueError(f"Geçersiz camera_id: {cid!r}")
        return cls(
            camera_id=cid,
            name=str(data.get("name") or cid).strip()[:80],
            location=str(data.get("location") or "Mağaza İçi").strip()[:80],
            host=str(data.get("host") or "").strip()[:120],
            rtsp_port=max(1, min(65535, int(data.get("rtsp_port") or 554))),
            record_stream="/" + str(data.get("record_stream") or "/stream1").strip().lstrip("/"),
            analysis_stream="/" + str(data.get("analysis_stream") or "/stream2").strip().lstrip("/"),
            enabled=bool(data.get("enabled", True)),
            zones=dict(data.get("zones") or {}) if isinstance(data.get("zones"), dict) else {},
            entry_line=dict(data["entry_line"]) if isinstance(data.get("entry_line"), dict) else None,
        )


class VisionConfigStore:
    """Tüm Windows kullanıcıları tarafından paylaşılan çoklu kamera yapılandırma deposu.

    Parolalar JSON dosyasına ASLA düz metin yazılmaz; makine kapsamlı DPAPI
    dosyalarında (`camera_creds_<id>.dpapi` veya eski `camera_access.dpapi`) tutulur.
    """

    def __init__(
        self,
        storage_dir: Optional[Path | str] = None,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        self.storage_dir = Path(storage_dir) if storage_dir else DEFAULT_STORAGE_DIR
        self.cameras_path = self.storage_dir / "vision_cameras.json"
        self.legacy_access_path = self.storage_dir / "camera_access.dpapi"
        self.retention_days = max(1, min(365, int(retention_days)))
        self._lock = threading.RLock()
        self.storage_dir.mkdir(parents=True, exist_ok=True)

    def _creds_path(self, camera_id: str) -> Path:
        if not _SAFE_ID_RE.match(camera_id):
            raise ValueError(f"Geçersiz camera_id: {camera_id!r}")
        return self.storage_dir / f"camera_creds_{camera_id}.dpapi"

    def _read_all_raw(self) -> Dict[str, Any]:
        if not self.cameras_path.is_file():
            return {"retention_days": self.retention_days, "cameras": []}
        try:
            raw = json.loads(self.cameras_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("cameras"), list):
                return raw
        except (OSError, ValueError):
            pass
        return {"retention_days": self.retention_days, "cameras": []}

    def _write_all_raw(self, payload: Dict[str, Any]) -> None:
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.cameras_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.cameras_path)

    def list_cameras(self) -> List[CameraSpec]:
        with self._lock:
            raw = self._read_all_raw()
            cams: List[CameraSpec] = []
            for item in raw.get("cameras", []):
                if isinstance(item, dict):
                    cams.append(CameraSpec.from_dict(item))
            return cams

    def get_camera(self, camera_id: str) -> Optional[CameraSpec]:
        for cam in self.list_cameras():
            if cam.camera_id == camera_id:
                return cam
        return None

    def upsert_camera(self, spec: CameraSpec) -> CameraSpec:
        if spec.host and not is_valid_lan_host(spec.host):
            raise ValueError("Kamera adresi yalnızca yerel ağ (LAN) olabilir.")
        if not _SAFE_ID_RE.match(spec.camera_id):
            raise ValueError(f"Geçersiz camera_id: {spec.camera_id!r}")
        with self._lock:
            raw = self._read_all_raw()
            cams = [c for c in raw.get("cameras", []) if isinstance(c, dict) and c.get("camera_id") != spec.camera_id]
            cams.append(spec.to_public_dict())
            raw["cameras"] = cams
            raw["retention_days"] = self.retention_days
            self._write_all_raw(raw)
        return spec

    def remove_camera(self, camera_id: str) -> bool:
        with self._lock:
            raw = self._read_all_raw()
            before = len(raw.get("cameras", []))
            raw["cameras"] = [c for c in raw.get("cameras", []) if isinstance(c, dict) and c.get("camera_id") != camera_id]
            removed = len(raw["cameras"]) < before
            if removed:
                self._write_all_raw(raw)
            if _SAFE_ID_RE.match(camera_id):
                self._creds_path(camera_id).unlink(missing_ok=True)
            return removed

    def save_credentials(
        self,
        camera_id: str,
        *,
        host: str,
        username: str,
        password: str,
        rtsp_port: int = 554,
        record_stream: str = "/stream1",
        analysis_stream: str = "/stream2",
    ) -> None:
        if not is_valid_lan_host(host):
            raise ValueError("Kamera adresi yalnızca yerel ağ (LAN) olabilir.")
        payload = json.dumps(
            {
                "host": str(host).strip(),
                "rtsp_port": int(rtsp_port or 554),
                "username": str(username or "").strip(),
                "password": str(password or ""),
                "record_stream": "/" + str(record_stream or "/stream1").strip().lstrip("/"),
                "analysis_stream": "/" + str(analysis_stream or "/stream2").strip().lstrip("/"),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        target = self._creds_path(camera_id)
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(machine_dpapi_seal(payload))
        tmp.replace(target)

    def load_credentials(self, camera_id: str) -> Optional[Dict[str, Any]]:
        candidates = [self._creds_path(camera_id)]
        if camera_id == "cam_main":
            candidates.append(self.legacy_access_path)
        for path in candidates:
            if path.is_file():
                try:
                    data = json.loads(machine_dpapi_unseal(path.read_bytes()).decode("utf-8"))
                    if isinstance(data, dict) and data.get("host"):
                        return data
                except (OSError, ValueError):
                    continue
        return None
