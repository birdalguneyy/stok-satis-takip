"""AES-256-GCM şifreli yerel video klip kaydedici ve 3 günlük otomatik temizlik."""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import tempfile
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import TURKEY_TZ
from app.vision.config import DEFAULT_RETENTION_DAYS, DEFAULT_STORAGE_DIR, machine_dpapi_seal, machine_dpapi_unseal

MAGIC_HEADER = b"GMV1"
NONCE_SIZE = 12
_DAY_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class EncryptedClipRecorder:
    """Klipleri diske yalnızca AES-256-GCM şifreli (.mp4.enc) yazar; anahtarı makine DPAPI ile korur."""

    def __init__(
        self,
        storage_dir: Optional[Path | str] = None,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        self.storage_dir = Path(storage_dir) if storage_dir else DEFAULT_STORAGE_DIR
        self.clips_dir = self.storage_dir / "encrypted_clips"
        self.key_path = self.storage_dir / "vault_key.dpapi"
        self.retention_days = max(1, min(365, int(retention_days)))
        self._lock = threading.RLock()
        self.clips_dir.mkdir(parents=True, exist_ok=True)
        self._key: bytes = self._load_or_create_key()

    def _load_or_create_key(self) -> bytes:
        with self._lock:
            if self.key_path.is_file():
                key = machine_dpapi_unseal(self.key_path.read_bytes())
                if len(key) == 32:
                    return key
            key = os.urandom(32)
            self.storage_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.key_path.with_suffix(".tmp")
            tmp.write_bytes(machine_dpapi_seal(key))
            tmp.replace(self.key_path)
            return key

    def _day_folder(self, dt: datetime) -> Path:
        folder = self.clips_dir / dt.strftime("%Y-%m-%d")
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def write_encrypted_clip(
        self,
        frames: List[np.ndarray],
        *,
        camera_id: str,
        fps: float = 10.0,
        tag: str = "motion",
        timestamp: Optional[datetime] = None,
        extra_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not frames:
            raise ValueError("Kaydedilecek en az 1 kare gerekli.")
        now_dt = timestamp or datetime.now(TURKEY_TZ)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=TURKEY_TZ)
        safe_cam = re.sub(r"[^a-zA-Z0-9_-]", "_", str(camera_id or "cam_main"))[:32]
        safe_tag = re.sub(r"[^a-zA-Z0-9_-]", "_", str(tag or "motion"))[:24]
        clip_id = uuid.uuid4().hex[:10]
        h, w = frames[0].shape[:2]
        fps_val = max(1.0, min(60.0, float(fps)))

        day_dir = self._day_folder(now_dt)
        final_name = f"{safe_cam}_{safe_tag}_{now_dt.strftime('%H%M%S')}_{clip_id}.mp4.enc"
        final_path = day_dir / final_name

        fd, tmp_mp4_str = tempfile.mkstemp(prefix="gmv_", suffix=".mp4", dir=str(self.clips_dir))
        os.close(fd)
        tmp_mp4 = Path(tmp_mp4_str)
        try:
            writer = cv2.VideoWriter(str(tmp_mp4), cv2.VideoWriter_fourcc(*"mp4v"), fps_val, (w, h))
            if not writer.isOpened():
                writer.release()
                raise RuntimeError("MP4 VideoWriter açılamadı.")
            try:
                for frame in frames:
                    if frame.shape[:2] != (h, w):
                        frame = cv2.resize(frame, (w, h))
                    writer.write(frame)
            finally:
                writer.release()

            plain_mp4 = tmp_mp4.read_bytes()
        finally:
            tmp_mp4.unlink(missing_ok=True)

        metadata = {
            "clip_id": clip_id,
            "camera_id": safe_cam,
            "tag": safe_tag,
            "recorded_at": now_dt.isoformat(),
            "frame_count": len(frames),
            "fps": fps_val,
            "width": w,
            "height": h,
            "plain_size": len(plain_mp4),
            "retention_days": self.retention_days,
        }
        if extra_meta:
            metadata["extra"] = dict(extra_meta)

        meta_bytes = json.dumps(metadata, ensure_ascii=False).encode("utf-8")
        nonce = os.urandom(NONCE_SIZE)
        header = MAGIC_HEADER + nonce + struct.pack(">I", len(meta_bytes)) + meta_bytes
        ciphertext = AESGCM(self._key).encrypt(nonce, plain_mp4, header)

        tmp_enc = final_path.with_suffix(".enc.tmp")
        tmp_enc.write_bytes(header + ciphertext)
        tmp_enc.replace(final_path)

        return {
            "clip_id": clip_id,
            "path": str(final_path),
            "rel_path": f"{day_dir.name}/{final_name}",
            "encrypted_size": final_path.stat().st_size,
            "metadata": metadata,
        }

    def decrypt_clip(self, enc_path: Path | str) -> Tuple[Dict[str, Any], bytes]:
        path = Path(enc_path).resolve()
        if not path.is_relative_to(self.clips_dir.resolve()):
            raise PermissionError("Klip yolu izin verilen kayıt klasörü dışında.")
        raw = path.read_bytes()
        if len(raw) < 4 + NONCE_SIZE + 4 or raw[:4] != MAGIC_HEADER:
            raise ValueError("Geçersiz şifreli klip başlığı.")
        nonce = raw[4 : 4 + NONCE_SIZE]
        meta_len = struct.unpack(">I", raw[4 + NONCE_SIZE : 4 + NONCE_SIZE + 4])[0]
        header_end = 4 + NONCE_SIZE + 4 + meta_len
        if header_end > len(raw):
            raise ValueError("Bozuk şifreli klip metadata alanı.")
        header = raw[:header_end]
        meta_bytes = raw[4 + NONCE_SIZE + 4 : header_end]
        ciphertext = raw[header_end:]
        plain_mp4 = AESGCM(self._key).decrypt(nonce, ciphertext, header)
        metadata = json.loads(meta_bytes.decode("utf-8"))
        return metadata, plain_mp4

    def list_clips(self, date_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        if not self.clips_dir.is_dir():
            return out
        for day_dir in sorted(self.clips_dir.iterdir(), reverse=True):
            if not day_dir.is_dir() or not _DAY_DIR_RE.match(day_dir.name):
                continue
            if date_filter and day_dir.name != date_filter:
                continue
            for fp in sorted(day_dir.glob("*.mp4.enc"), reverse=True):
                out.append(
                    {
                        "date": day_dir.name,
                        "name": fp.name,
                        "rel_path": f"{day_dir.name}/{fp.name}",
                        "size_bytes": fp.stat().st_size,
                    }
                )
        return out

    def purge_expired_clips(self, now: Optional[datetime] = None) -> int:
        """retention_days (varsayılan 3 gün) süresini aşan tarih klasörlerini ve .enc kliplerini siler."""
        if not self.clips_dir.is_dir():
            return 0
        now_dt = now or datetime.now(TURKEY_TZ)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=TURKEY_TZ)
        cutoff_date = (now_dt - timedelta(days=self.retention_days)).date()
        removed = 0
        for child in list(self.clips_dir.iterdir()):
            if not child.is_dir() or not _DAY_DIR_RE.match(child.name):
                continue
            try:
                folder_date = datetime.strptime(child.name, "%Y-%m-%d").date()
            except ValueError:
                continue
            if folder_date < cutoff_date:
                file_count = sum(1 for f in child.rglob("*") if f.is_file())
                shutil.rmtree(child, ignore_errors=False)
                removed += max(1, file_count)
        return removed
