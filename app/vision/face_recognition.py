"""Aşama 7: Müşteri yüz tanıma (OpenCV YuNet + SFace 128-D), tek anahtarlı açık rıza geçidi ve kalıcı silme.

Notlar:
- Çalışan yoklaması için kullanılmaz.
- Eşleşmeyen/kayıtsız yüzlerin hiçbir verisi diske yazılmaz.
- Test aşamasında `require_explicit_consent=False`; yayına alırken tek noktadan `True` yapıldığında
  açık rıza onayı olmadan yüz kaydı engellenir.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

from app.config import TURKEY_TZ
from app.vision.config import DEFAULT_STORAGE_DIR, machine_dpapi_seal, machine_dpapi_unseal
from app.vision.people_tracker import DEFAULT_MODELS_DIR

YUNET_MODEL_NAME = "face_detection_yunet_2023mar.onnx"
SFACE_MODEL_NAME = "face_recognition_sface_2021dec.onnx"
YUNET_URL = "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx"
SFACE_URL = "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx"


def _now_iso() -> str:
    return datetime.now(TURKEY_TZ).isoformat(timespec="seconds")


def _download_atomic(url: str, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    req = urllib.request.Request(url, headers={"User-Agent": "GallusVision/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        tmp.write_bytes(resp.read())
    tmp.replace(target)


def ensure_face_models(models_dir: Optional[Path | str] = None) -> Tuple[Path, Path]:
    """YuNet ve SFace ONNX modellerini E:\\GallusVision\\models içine indirir (varsa tekrar indirmez)."""
    base = Path(models_dir) if models_dir else DEFAULT_MODELS_DIR
    base.mkdir(parents=True, exist_ok=True)
    yunet_path = base / YUNET_MODEL_NAME
    sface_path = base / SFACE_MODEL_NAME
    if not yunet_path.is_file() or yunet_path.stat().st_size < 10_000:
        _download_atomic(YUNET_URL, yunet_path)
    if not sface_path.is_file() or sface_path.stat().st_size < 1_000_000:
        _download_atomic(SFACE_URL, sface_path)
    return yunet_path, sface_path


def _cosine_sim(a: np.ndarray, b: np.ndarray) -> float:
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom < 1e-6:
        return 0.0
    return float(np.dot(a, b) / denom)


class CustomerFaceVault:
    """Makine kapsamlı DPAPI ile şifreli yüz vektörü kasası (çalışan, sohbet misafiri, müşteri).

    `require_explicit_consent`:
      - False (test aşaması): rıza bayrağı olmadan kayıt yapılabilir.
      - True (yayın modu): `profile_type='customer'` için `consent_given=True` olmadan kayıt reddedilir.
    """

    def __init__(
        self,
        storage_dir: Optional[Path | str] = None,
        *,
        require_explicit_consent: bool = False,
        similarity_threshold: float = 0.40,
        max_poses_per_customer: int = 12,
        auto_enrich_enabled: bool = True,
        auto_enrich_min_sim: float = 0.60,
        auto_enrich_max_dup_sim: float = 0.92,
        auto_enrich_cooldown_sec: float = 60.0,
    ) -> None:
        self.storage_dir = Path(storage_dir) if storage_dir else DEFAULT_STORAGE_DIR
        self.vault_path = self.storage_dir / "face_vault.dpapi"
        self.require_explicit_consent = bool(require_explicit_consent)
        self.similarity_threshold = float(similarity_threshold)
        self.max_poses_per_customer = max(2, int(max_poses_per_customer))
        self.auto_enrich_enabled = bool(auto_enrich_enabled)
        self.auto_enrich_min_sim = float(auto_enrich_min_sim)
        self.auto_enrich_max_dup_sim = float(auto_enrich_max_dup_sim)
        self.auto_enrich_cooldown_sec = max(5.0, float(auto_enrich_cooldown_sec))
        self._last_auto_enrich: Dict[str, float] = {}
        self._lock = threading.RLock()
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self._profiles: Dict[str, Dict[str, Any]] = self._load()

    def _load(self) -> Dict[str, Dict[str, Any]]:
        if not self.vault_path.is_file():
            return {}
        try:
            raw = json.loads(machine_dpapi_unseal(self.vault_path.read_bytes()).decode("utf-8"))
            if isinstance(raw, dict):
                return raw
        except (OSError, ValueError):
            pass
        return {}

    def _save(self) -> None:
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._profiles, ensure_ascii=False).encode("utf-8")
        tmp = self.vault_path.with_suffix(".tmp")
        tmp.write_bytes(machine_dpapi_seal(payload))
        tmp.replace(self.vault_path)

    def set_require_explicit_consent(self, enabled: bool) -> None:
        """Yayına alırken tek çağrıyla açık rıza zorunluluğunu açar/kapatır."""
        with self._lock:
            self.require_explicit_consent = bool(enabled)

    def enroll_embedding(
        self,
        *,
        customer_id: str,
        display_name: str,
        embedding: np.ndarray,
        profile_type: str = "customer",
        role: str = "",
        consent_given: bool = False,
        consent_version: str = "v1",
        recorded_by: str = "Kasiyer",
        photo_rel: Optional[str] = None,
    ) -> Dict[str, Any]:
        cid = str(customer_id or "").strip()
        if not cid:
            return {"ok": False, "message": "customer_id gerekli."}
        raw_type = str(profile_type or "customer").strip().lower()
        if raw_type in ("staff", "employee", "owner", "calisan", "sahip"):
            p_type = "staff"
        elif raw_type in ("guest", "regular", "friend", "misafir", "sohbet"):
            p_type = "guest"
        else:
            p_type = "customer"
        if p_type == "customer" and self.require_explicit_consent and not consent_given:
            return {
                "ok": False,
                "consent_required": True,
                "message": "Yayın modu aktif: müşteri yüz kaydı için açık rıza zorunludur.",
            }

        vec = np.asarray(embedding, dtype=np.float32).flatten()
        norm = float(np.linalg.norm(vec))
        if vec.size < 16 or norm < 1e-6:
            return {"ok": False, "message": "Geçersiz yüz vektörü."}
        vec = vec / norm
        vec_list = [round(float(x), 6) for x in vec]

        with self._lock:
            prof = self._profiles.get(cid)
            if prof is None:
                default_role = "personel" if p_type == "staff" else ("misafir" if p_type == "guest" else "musteri")
                prof = {
                    "customer_id": cid,
                    "display_name": str(display_name or cid)[:80],
                    "profile_type": p_type,
                    "role": str(role or default_role)[:40],
                    "embeddings": [],
                    "auto_enriched_count": 0,
                    "consent_given": bool(consent_given),
                    "consent_version": str(consent_version or "v1"),
                    "consent_recorded_at": _now_iso() if consent_given else None,
                    "recorded_by": str(recorded_by or "Kasiyer")[:60],
                    "photo_rel": str(photo_rel)[:180] if photo_rel else None,
                    "created_at": _now_iso(),
                    "updated_at": _now_iso(),
                }
                self._profiles[cid] = prof
            else:
                if consent_given and not prof.get("consent_given"):
                    prof["consent_given"] = True
                    prof["consent_version"] = str(consent_version or "v1")
                    prof["consent_recorded_at"] = _now_iso()
                prof["display_name"] = str(display_name or prof["display_name"])[:80]
                prof["profile_type"] = p_type
                if role:
                    prof["role"] = str(role)[:40]
                if photo_rel:
                    prof["photo_rel"] = str(photo_rel)[:180]
                prof["updated_at"] = _now_iso()

            poses = list(prof.get("embeddings") or [])
            poses.append(vec_list)
            # İlk kayıtlı (anchor) poz asla silinmez; kimlik kaymasını önler
            if len(poses) > self.max_poses_per_customer:
                poses = [poses[0]] + poses[-(self.max_poses_per_customer - 1) :]
            prof["embeddings"] = poses
            self._save()
            return {
                "ok": True,
                "customer_id": cid,
                "profile_type": p_type,
                "role": prof.get("role"),
                "photo_rel": prof.get("photo_rel"),
                "poses_stored": len(prof["embeddings"]),
                "consent_given": bool(prof["consent_given"]),
            }

    def enroll_staff_embedding(
        self,
        *,
        staff_id: str,
        display_name: str,
        embedding: np.ndarray,
        role: str = "personel",
        recorded_by: str = "Patron",
        photo_rel: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Çalışanı kamerada müşteriden ayırmak için yüz vektörünü kaydeder (yoklamada kullanılmaz)."""
        return self.enroll_embedding(
            customer_id=str(staff_id),
            display_name=str(display_name),
            embedding=embedding,
            profile_type="staff",
            role=role,
            consent_given=False,
            recorded_by=recorded_by,
            photo_rel=photo_rel,
        )

    def maybe_auto_enrich(self, customer_id: str, embedding: np.ndarray, *, similarity: float, now_ts: Optional[float] = None) -> bool:
        """Yüksek güvenli eşleşmede ilk referans pozu (anchor) koruyarak yeni açı/ışık vektörü ekler."""
        if not self.auto_enrich_enabled or similarity < self.auto_enrich_min_sim:
            return False
        ts = float(now_ts if now_ts is not None else time.time())
        cid = str(customer_id or "").strip()
        vec = np.asarray(embedding, dtype=np.float32).flatten()
        norm = float(np.linalg.norm(vec))
        if not cid or vec.size < 16 or norm < 1e-6:
            return False
        vec = vec / norm

        with self._lock:
            prof = self._profiles.get(cid)
            if prof is None:
                return False
            last_t = self._last_auto_enrich.get(cid, 0.0)
            if (ts - last_t) < self.auto_enrich_cooldown_sec:
                return False
            poses = list(prof.get("embeddings") or [])
            if not poses:
                return False
            max_dup = -1.0
            for g in poses:
                gv = np.asarray(g, dtype=np.float32)
                if gv.shape == vec.shape:
                    sc = _cosine_sim(vec, gv)
                    if sc > max_dup:
                        max_dup = sc
            if max_dup >= self.auto_enrich_max_dup_sim:
                return False
            poses.append([round(float(x), 6) for x in vec])
            if len(poses) > self.max_poses_per_customer:
                # Anchor poz (poses[0]) her zaman korunur
                poses = [poses[0]] + poses[-(self.max_poses_per_customer - 1) :]
            prof["embeddings"] = poses
            prof["auto_enriched_count"] = int(prof.get("auto_enriched_count") or 0) + 1
            prof["updated_at"] = _now_iso()
            self._last_auto_enrich[cid] = ts
            self._save()
            return True

    def match_embedding(self, embedding: np.ndarray, *, auto_enrich: bool = False) -> Optional[Dict[str, Any]]:
        """Yalnızca kayıtlı profillerle karşılaştırır; eşleşmeyen yüzün verisi saklanmaz."""
        vec = np.asarray(embedding, dtype=np.float32).flatten()
        if vec.size < 16 or float(np.linalg.norm(vec)) < 1e-6:
            return None
        vec = vec / float(np.linalg.norm(vec))

        best_id = None
        best_prof = None
        best_score = -1.0
        with self._lock:
            for cid, prof in self._profiles.items():
                for g in prof.get("embeddings") or []:
                    gv = np.asarray(g, dtype=np.float32)
                    if gv.shape != vec.shape:
                        continue
                    sc = _cosine_sim(vec, gv)
                    if sc > best_score:
                        best_score = sc
                        best_id = cid
                        best_prof = prof

        if best_id is not None and best_prof is not None and best_score >= self.similarity_threshold:
            enriched = False
            if auto_enrich:
                enriched = self.maybe_auto_enrich(best_id, vec, similarity=best_score)
            return {
                "customer_id": best_id,
                "display_name": best_prof.get("display_name", best_id),
                "profile_type": best_prof.get("profile_type", "customer"),
                "role": best_prof.get("role", "musteri"),
                "similarity": round(best_score, 4),
                "auto_enriched": enriched,
            }
        return None

    def revoke_and_delete(self, customer_id: str) -> bool:
        """Müşteri rızasını geri çektiğinde tüm yüz vektörlerini kalıcı olarak siler."""
        cid = str(customer_id or "").strip()
        with self._lock:
            if cid not in self._profiles:
                return False
            del self._profiles[cid]
            self._save()
            return True

    def list_profiles(self, profile_type: Optional[str] = None) -> List[Dict[str, Any]]:
        """Embedding vektörlerini döndürmeden yalnızca kayıtlı profil meta bilgisini listeler."""
        filt = str(profile_type).lower() if profile_type else None
        with self._lock:
            return [
                {
                    "customer_id": p["customer_id"],
                    "display_name": p["display_name"],
                    "profile_type": p.get("profile_type", "customer"),
                    "role": p.get("role", "musteri"),
                    "photo_rel": p.get("photo_rel"),
                    "poses_stored": len(p.get("embeddings") or []),
                    "auto_enriched_count": int(p.get("auto_enriched_count") or 0),
                    "consent_given": bool(p.get("consent_given")),
                    "consent_version": p.get("consent_version"),
                    "consent_recorded_at": p.get("consent_recorded_at"),
                    "updated_at": p.get("updated_at"),
                }
                for p in self._profiles.values()
                if filt is None or p.get("profile_type", "customer") == filt
            ]


class FaceRecognitionEngine:
    """OpenCV YuNet + SFace tabanlı müşteri yüz tanıma motoru."""

    def __init__(
        self,
        *,
        vault: Optional[CustomerFaceVault] = None,
        models_dir: Optional[Path | str] = None,
        score_threshold: float = 0.70,
        nms_threshold: float = 0.30,
        input_size: Tuple[int, int] = (320, 320),
    ) -> None:
        self.yunet_path, self.sface_path = ensure_face_models(models_dir)
        self.vault = vault or CustomerFaceVault()
        self.detector = cv2.FaceDetectorYN.create(
            str(self.yunet_path),
            "",
            input_size,
            float(score_threshold),
            float(nms_threshold),
            5000,
        )
        self.recognizer = cv2.FaceRecognizerSF.create(str(self.sface_path), "")
        self._ema_ms: Optional[float] = None

    def detect_and_extract(self, frame_bgr: np.ndarray) -> Tuple[List[Dict[str, Any]], float]:
        h, w = frame_bgr.shape[:2]
        t0 = time.perf_counter()
        self.detector.setInputSize((w, h))
        _, faces = self.detector.detect(frame_bgr)
        out: List[Dict[str, Any]] = []
        if faces is not None and len(faces) > 0:
            for face in faces:
                x, y, bw, bh = int(face[0]), int(face[1]), int(face[2]), int(face[3])
                score = float(face[-1])
                aligned = self.recognizer.alignCrop(frame_bgr, face)
                feat = self.recognizer.feature(aligned)
                out.append(
                    {
                        "bbox": [x, y, x + bw, y + bh],
                        "score": round(score, 3),
                        "embedding": feat.flatten(),
                    }
                )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return out, elapsed_ms

    def enroll_from_frame(
        self,
        frame_bgr: np.ndarray,
        *,
        customer_id: str,
        display_name: str,
        profile_type: str = "customer",
        role: str = "",
        consent_given: bool = False,
        recorded_by: str = "Kasiyer",
        photo_rel: Optional[str] = None,
    ) -> Dict[str, Any]:
        raw_type = str(profile_type or "customer").strip().lower()
        if raw_type in ("staff", "employee", "owner", "calisan", "sahip"):
            p_type = "staff"
        elif raw_type in ("guest", "regular", "friend", "misafir", "sohbet"):
            p_type = "guest"
        else:
            p_type = "customer"
        if p_type == "customer" and self.vault.require_explicit_consent and not consent_given:
            return {
                "ok": False,
                "consent_required": True,
                "message": "Yayın modu aktif: müşteri yüz kaydı için açık rıza zorunludur.",
            }
        detected, _ = self.detect_and_extract(frame_bgr)
        if not detected:
            return {"ok": False, "message": "Karede net yüz algılanamadı."}
        best = max(detected, key=lambda d: d["score"])
        return self.vault.enroll_embedding(
            customer_id=customer_id,
            display_name=display_name,
            embedding=best["embedding"],
            profile_type=p_type,
            role=role,
            consent_given=consent_given,
            recorded_by=recorded_by,
            photo_rel=photo_rel,
        )

    def enroll_staff_from_frame(
        self,
        frame_bgr: np.ndarray,
        *,
        staff_id: str,
        display_name: str,
        role: str = "personel",
        recorded_by: str = "Patron",
        photo_rel: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Canlı/örnek kareden çalışan yüzünü kaydeder (kamerada müşteriden ayırmak içindir)."""
        return self.enroll_from_frame(
            frame_bgr,
            customer_id=staff_id,
            display_name=display_name,
            profile_type="staff",
            role=role,
            consent_given=False,
            recorded_by=recorded_by,
            photo_rel=photo_rel,
        )

    def identify_frame(self, frame_bgr: np.ndarray) -> Dict[str, Any]:
        detected, inf_ms = self.detect_and_extract(frame_bgr)
        self._ema_ms = inf_ms if self._ema_ms is None else (0.85 * self._ema_ms + 0.15 * inf_ms)
        matches: List[Dict[str, Any]] = []
        unmatched = 0
        for item in detected:
            hit = self.vault.match_embedding(item["embedding"], auto_enrich=True)
            if hit is not None:
                matches.append({**hit, "bbox": item["bbox"], "detect_score": item["score"]})
            else:
                # Eşleşmeyen yüz verisi hiçbir yere kaydedilmez, yalnızca sayılır
                unmatched += 1
        return {
            "faces_detected": len(detected),
            "matches": matches,
            "unmatched_discarded": unmatched,
            "require_explicit_consent": self.vault.require_explicit_consent,
            "inference_ms": round(inf_ms, 2),
            "inference_fps": round(1000.0 / max(1e-3, self._ema_ms), 2),
        }
