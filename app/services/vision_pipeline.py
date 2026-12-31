"""Modüler Bilgisayarlı Görü (CV) Hattı — GTX 1070 / Ryzen 1600X / 16 GB RAM için Optimize.

Sıfır ağır dış bağımlılık (yalnızca OpenCV 5 + NumPy):
- OpenCL / GPU hızlandırma otomatik algılama (GTX 1070'te kullanılabilirse aktif eder).
- PTZZoneTracker: Oynar başlıklı (Tapo TC71 / C200) kamera konum değiştirdiğinde
  kaymayı/hareketi algılar, kamera dönerken yanlış alarmları bastırır ve
  kapı / dış kısım / zemin / raf bölgelerini homografi (ORB + RANSAC) ile otomatik günceller.
- StaffReIDBank: Çalışanların görünüm imzasını (üst/alt HSV renk histogramı + kenar yoğunluğu)
  öğrenir ve kalıcı olarak saklar; çalışanları müşteri sayımından ve hırsızlık alarmlarından hariç tutar.
- PersonAndBagTracker: Kişi ve poşet (alışveriş/mama poşeti) takibi, kapı çizgisi geçiş yönüyle
  benzersiz müşteri giriş/çıkış sayımı ve fişsiz çıkış tespiti.
"""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

logger = logging.getLogger(__name__)


def configure_hardware_acceleration() -> Dict[str, Any]:
    """GTX 1070 (OpenCL/CUDA) veya Ryzen 1600X çoklu iş parçacığı optimizasyonunu etkinleştirir."""
    info: Dict[str, Any] = {
        "opencv_version": getattr(cv2, "__version__", "unknown"),
        "opencl_available": False,
        "opencl_enabled": False,
        "cuda_devices": 0,
        "threads": 0,
        "backend": "cpu",
    }
    try:
        # Ryzen 1600X (6C/12T) için makul iş parçacığı sayısı (POS uygulamasını kilitlemez)
        cv2.setNumThreads(4)
        info["threads"] = cv2.getNumThreads()
    except Exception:
        pass

    try:
        cuda_mod = getattr(cv2, "cuda", None)
        if cuda_mod is not None and hasattr(cuda_mod, "getCudaEnabledDeviceCount"):
            cnt = int(cuda_mod.getCudaEnabledDeviceCount())
            info["cuda_devices"] = cnt
            if cnt > 0:
                info["backend"] = "cuda"
    except Exception:
        pass

    try:
        if hasattr(cv2, "ocl") and cv2.ocl.haveOpenCL():
            info["opencl_available"] = True
            cv2.ocl.setUseOpenCL(True)
            info["opencl_enabled"] = bool(cv2.ocl.useOpenCL())
            if info["opencl_enabled"] and info["backend"] == "cpu":
                info["backend"] = "opencl"
    except Exception:
        pass

    return info


# ----------------------------------------------------------------------
# ÇALIŞAN ÖĞRENME & RE-ID (TEKRAR SAYIM ÖNLEME)
# ----------------------------------------------------------------------

def extract_person_embedding(crop_bgr: np.ndarray) -> Optional[np.ndarray]:
    """Kişi kırpıntısından aydınlanmaya dayanıklı, hızlı L2-normalize görünüm vektörü çıkarır."""
    if crop_bgr is None or crop_bgr.size == 0:
        return None
    h, w = crop_bgr.shape[:2]
    if h < 16 or w < 10:
        return None

    try:
        resized = cv2.resize(crop_bgr, (48, 96), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(resized, cv2.COLOR_BGR2HSV)

        # Üst gövde (kıyafet/önlük), orta gövde ve alt gövde (pantolon) için ayrı histogramlar
        parts = [
            hsv[8:42, 6:42],   # üst gövde
            hsv[36:66, 6:42],  # bel / önlük / orta
            hsv[62:92, 8:40],  # alt gövde
        ]
        feats: List[np.ndarray] = []
        for p in parts:
            h_hist = cv2.calcHist([p], [0], None, [12], [0, 180]).flatten()
            s_hist = cv2.calcHist([p], [1], None, [8], [0, 256]).flatten()
            v_hist = cv2.calcHist([p], [2], None, [6], [0, 256]).flatten()
            # L1 normalize per channel to reduce global brightness bias
            for arr in (h_hist, s_hist, v_hist):
                total = float(arr.sum())
                if total > 1e-6:
                    arr = arr / total
                feats.append(arr.astype(np.float32))

        # En-boy oranı özelliği (boy/omuz profili)
        aspect = np.array([min(1.0, (h / max(1.0, float(w))) / 4.0)], dtype=np.float32)
        feats.append(aspect)

        vec = np.concatenate(feats).astype(np.float32)
        norm = float(np.linalg.norm(vec))
        if norm < 1e-6:
            return None
        return vec / norm
    except Exception:
        return None


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    if a is None or b is None or a.shape != b.shape:
        return 0.0
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom < 1e-6:
        return 0.0
    return float(np.dot(a, b) / denom)


class StaffReIDBank:
    """Öğrenilen çalışan profillerini diskte tutar ve gelen kişi kırpıntılarını eşleştirir."""

    def __init__(self, profiles_path: Path, similarity_threshold: float = 0.80) -> None:
        self.profiles_path = Path(profiles_path)
        self.similarity_threshold = float(similarity_threshold)
        self._profiles: List[Dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self.profiles_path.exists():
            return
        try:
            raw = json.loads(self.profiles_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                loaded: List[Dict[str, Any]] = []
                for item in raw:
                    if not isinstance(item, dict) or (not item.get("embedding") and not item.get("embeddings")):
                        continue
                    gallery = item.get("embeddings")
                    if not isinstance(gallery, list) or not gallery:
                        gallery = [item["embedding"]]
                    clean_gallery = [
                        [float(x) for x in g]
                        for g in gallery[:8]
                        if isinstance(g, list) and len(g) > 10
                    ]
                    if not clean_gallery:
                        continue
                    loaded.append({
                        "id": str(item.get("id") or f"staff_{uuid.uuid4().hex[:8]}"),
                        "name": str(item.get("name") or "Çalışan")[:60],
                        "role": str(item.get("role") or "personel")[:40],
                        "embedding": clean_gallery[0],
                        "embeddings": clean_gallery,
                        "photo_rel": item.get("photo_rel") or None,
                        "samples": int(item.get("samples") or len(clean_gallery)),
                        "created_at": item.get("created_at") or "",
                        "last_seen_at": item.get("last_seen_at") or "",
                    })
                self._profiles = loaded
        except Exception as exc:
            logger.warning("Çalışan profilleri okunamadı: %s", exc)

    def _save(self) -> None:
        try:
            self.profiles_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.profiles_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._profiles, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.profiles_path)
        except Exception as exc:
            logger.warning("Çalışan profilleri kaydedilemedi: %s", exc)

    def list_public(self) -> List[Dict[str, Any]]:
        return [
            {
                "id": p["id"],
                "name": p["name"],
                "role": p["role"],
                "samples": p["samples"],
                "poses_stored": len(p.get("embeddings") or [p.get("embedding")]),
                "photo_rel": p.get("photo_rel"),
                "auto_learned": bool(p.get("auto_learned", False)),
                "created_at": p.get("created_at", ""),
                "last_seen_at": p.get("last_seen_at", ""),
            }
            for p in self._profiles
        ]

    def enroll(
        self,
        *,
        name: str,
        crop_bgr: Optional[np.ndarray] = None,
        embedding: Optional[np.ndarray] = None,
        role: str = "personel",
        timestamp: str = "",
        staff_id: Optional[str] = None,
        photo_rel: Optional[str] = None,
        auto_learned: bool = False,
    ) -> Optional[Dict[str, Any]]:
        vec = embedding if embedding is not None else extract_person_embedding(crop_bgr)
        if vec is None:
            return None
        vec = vec.astype(np.float32)
        norm = float(np.linalg.norm(vec))
        if norm < 1e-6:
            return None
        vec = vec / norm
        vec_list = [round(float(x), 6) for x in vec]

        clean_name = str(name or "Çalışan").strip()[:60] or "Çalışan"
        # Aynı isim veya ID varsa çoklu-açı hafıza galerisine ekle (max 8 farklı açı/ışık vektörü)
        for p in self._profiles:
            if (staff_id and p["id"] == staff_id) or (p["name"].lower() == clean_name.lower() and not staff_id):
                old_v = np.array(p["embedding"], dtype=np.float32)
                n = int(p.get("samples") or 1)
                alpha = max(0.15, 1.0 / (n + 1))
                merged = (1.0 - alpha) * old_v + alpha * vec
                mn = float(np.linalg.norm(merged))
                if mn > 1e-6:
                    merged = merged / mn
                p["embedding"] = [round(float(x), 6) for x in merged]
                gallery = list(p.get("embeddings") or [p["embedding"]])
                # Yeterince farklı bir açı/kıyafetse yeni poz olarak hafızaya ekle
                max_sim = max(cosine_similarity(vec, np.array(g, dtype=np.float32)) for g in gallery)
                if max_sim < 0.94 or len(gallery) < 3:
                    gallery.append(vec_list)
                    p["embeddings"] = gallery[-8:]
                if photo_rel:
                    p["photo_rel"] = photo_rel
                if auto_learned and "auto_learned" not in p:
                    p["auto_learned"] = True
                elif not auto_learned:
                    p["auto_learned"] = False
                p["samples"] = n + 1
                p["last_seen_at"] = timestamp or p.get("last_seen_at", "")
                self._save()
                return {
                    "id": p["id"],
                    "name": p["name"],
                    "role": p["role"],
                    "samples": p["samples"],
                    "poses_stored": len(p.get("embeddings") or [p["embedding"]]),
                    "photo_rel": p.get("photo_rel"),
                    "updated": True,
                }

        new_prof = {
            "id": staff_id or f"staff_{uuid.uuid4().hex[:8]}",
            "name": clean_name,
            "role": str(role or "personel")[:40],
            "embedding": vec_list,
            "embeddings": [vec_list],
            "photo_rel": photo_rel,
            "auto_learned": bool(auto_learned),
            "samples": 1,
            "created_at": timestamp,
            "last_seen_at": timestamp,
        }
        self._profiles.append(new_prof)
        self._save()
        return {
            "id": new_prof["id"],
            "name": new_prof["name"],
            "role": new_prof["role"],
            "samples": 1,
            "poses_stored": 1,
            "photo_rel": photo_rel,
            "updated": False,
        }

    def rename(self, staff_id: str, new_name: str) -> Optional[Dict[str, Any]]:
        clean = str(new_name or "").strip()[:60]
        if not clean:
            return None
        for p in self._profiles:
            if p["id"] == staff_id:
                p["name"] = clean
                p["auto_learned"] = False
                self._save()
                return {
                    "id": p["id"],
                    "name": p["name"],
                    "role": p["role"],
                    "samples": p["samples"],
                    "photo_rel": p.get("photo_rel"),
                    "auto_learned": False,
                }
        return None

    def delete(self, staff_id: str) -> bool:
        before = len(self._profiles)
        self._profiles = [p for p in self._profiles if p["id"] != staff_id]
        if len(self._profiles) < before:
            self._save()
            return True
        return False

    def match(
        self,
        embedding: Optional[np.ndarray],
        *,
        timestamp: str = "",
        auto_adapt: bool = True,
    ) -> Tuple[Optional[Dict[str, Any]], float]:
        """Verilen görünüm vektörünü kayıtlı çalışanların tüm çoklu-açı hafıza galerisiyle karşılaştırır."""
        if embedding is None or not self._profiles:
            return None, 0.0

        best_prof: Optional[Dict[str, Any]] = None
        best_score = 0.0
        for p in self._profiles:
            gallery = p.get("embeddings") or [p["embedding"]]
            for g in gallery:
                pv = np.array(g, dtype=np.float32)
                score = cosine_similarity(embedding, pv)
                if score > best_score:
                    best_score = score
                    best_prof = p

        if best_prof is not None and best_score >= self.similarity_threshold:
            if timestamp:
                best_prof["last_seen_at"] = timestamp
            # Çok yüksek güvende hafif EMA uyarlaması (ışık değişimlerine dayanıklılık)
            if auto_adapt and best_score >= min(0.95, self.similarity_threshold + 0.10):
                old_v = np.array(best_prof["embedding"], dtype=np.float32)
                merged = 0.94 * old_v + 0.06 * embedding.astype(np.float32)
                mn = float(np.linalg.norm(merged))
                if mn > 1e-6:
                    best_prof["embedding"] = [round(float(x), 6) for x in (merged / mn)]
                    best_prof["samples"] = int(best_prof.get("samples") or 1) + 1
            return {
                "id": best_prof["id"],
                "name": best_prof["name"],
                "role": best_prof["role"],
                "score": round(best_score, 3),
            }, best_score

        return None, best_score


# ----------------------------------------------------------------------
# MÜŞTERİ PROFİLİ BANKASI & FİŞ EŞLEŞTİRME (CUSTOMER PROFILING)
# ----------------------------------------------------------------------

class CustomerProfileBank:
    """Müşterilerin görsel profillerini oluşturur, ziyaretlerini ve kesilen satış fişlerini eşleştirir."""

    def __init__(self, profiles_path: Path, similarity_threshold: float = 0.78) -> None:
        self.profiles_path = Path(profiles_path)
        self.similarity_threshold = float(similarity_threshold)
        self._profiles: List[Dict[str, Any]] = []
        self._seq = 1
        self._load()

    def _load(self) -> None:
        if not self.profiles_path.exists():
            return
        try:
            raw = json.loads(self.profiles_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                self._profiles = [x for x in raw if isinstance(x, dict) and x.get("id")][-400:]
                max_num = 0
                for p in self._profiles:
                    pid = str(p.get("id") or "")
                    if pid.startswith("CUST-") and pid[5:].isdigit():
                        max_num = max(max_num, int(pid[5:]))
                self._seq = max_num + 1
        except Exception as exc:
            logger.warning("Müşteri profilleri okunamadı: %s", exc)

    def _save(self) -> None:
        try:
            self.profiles_path.parent.mkdir(parents=True, exist_ok=True)
            self._profiles = self._profiles[-400:]
            tmp = self.profiles_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._profiles, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.profiles_path)
        except Exception as exc:
            logger.debug("Müşteri profilleri yazma uyarısı: %s", exc)

    def identify_or_create(
        self,
        embedding: Optional[np.ndarray],
        *,
        timestamp: str = "",
        snapshot_rel: Optional[str] = None,
    ) -> Dict[str, Any]:
        best_prof: Optional[Dict[str, Any]] = None
        best_score = 0.0
        if embedding is not None:
            for p in self._profiles:
                emb_list = p.get("embedding")
                if not emb_list:
                    continue
                pv = np.array(emb_list, dtype=np.float32)
                sc = cosine_similarity(embedding, pv)
                if sc > best_score:
                    best_score = sc
                    best_prof = p

        if best_prof is not None and best_score >= self.similarity_threshold:
            if embedding is not None:
                old_v = np.array(best_prof["embedding"], dtype=np.float32)
                merged = 0.88 * old_v + 0.12 * embedding.astype(np.float32)
                mn = float(np.linalg.norm(merged))
                if mn > 1e-6:
                    best_prof["embedding"] = [round(float(x), 5) for x in (merged / mn)]
            best_prof["last_seen_at"] = timestamp or best_prof.get("last_seen_at", "")
            if snapshot_rel:
                best_prof["latest_snapshot_rel"] = snapshot_rel
            self._save()
            return self._public_view(best_prof)

        pid = f"CUST-{self._seq:04d}"
        num = self._seq
        self._seq += 1
        new_p: Dict[str, Any] = {
            "id": pid,
            "label": f"Müşteri #{num}",
            "crm_customer_name": None,
            "embedding": [round(float(x), 5) for x in embedding] if embedding is not None else [],
            "visit_count": 1,
            "first_seen_at": timestamp,
            "last_seen_at": timestamp,
            "total_spent": 0.0,
            "receipt_count": 0,
            "linked_receipts": [],
            "no_purchase_exits": 0,
            "suspicious_incidents": 0,
            "theft_alerts": 0,
            "latest_snapshot_rel": snapshot_rel,
        }
        self._profiles.append(new_p)
        self._save()
        return self._public_view(new_p)

    def increment_visit(self, profile_id: str, timestamp: str = "", snapshot_rel: Optional[str] = None, photo_rel: Optional[str] = None) -> None:
        p = self._find(profile_id)
        if not p:
            return
        p["visit_count"] = int(p.get("visit_count") or 0) + 1
        if timestamp:
            p["last_seen_at"] = timestamp
        if snapshot_rel:
            p["latest_snapshot_rel"] = snapshot_rel
        if photo_rel:
            p["photo_rel"] = photo_rel
        self._save()

    def set_photo(self, profile_id: str, photo_rel: str) -> None:
        p = self._find(profile_id)
        if not p or not photo_rel:
            return
        p["photo_rel"] = photo_rel
        if not p.get("latest_snapshot_rel"):
            p["latest_snapshot_rel"] = photo_rel
        self._save()

    def link_sale(self, profile_id: str, sale_info: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        p = self._find(profile_id)
        if not p:
            return None
        amt = round(float(sale_info.get("total_amount") or 0.0), 2)
        cname = str(sale_info.get("customer_name") or "").strip()
        if cname and cname != "Mağaza Müşterisi":
            p["crm_customer_name"] = cname
            p["label"] = f"{cname} ({p['id']})"
        p["total_spent"] = round(float(p.get("total_spent") or 0.0) + amt, 2)
        p["receipt_count"] = int(p.get("receipt_count") or 0) + 1
        rec_entry = {
            "sale_id": sale_info.get("sale_id"),
            "receipt_no": sale_info.get("receipt_no"),
            "total_amount": amt,
            "payment_method": sale_info.get("payment_method"),
            "items_summary": sale_info.get("items_summary"),
            "sold_at": sale_info.get("sold_at"),
            "snapshot_rel": sale_info.get("snapshot_rel"),
            "clip_rel": sale_info.get("clip_rel"),
        }
        receipts = list(p.get("linked_receipts") or [])
        receipts.append(rec_entry)
        p["linked_receipts"] = receipts[-30:]
        self._save()
        return self._public_view(p)

    def record_incident(self, profile_id: Optional[str], kind: str) -> None:
        if not profile_id:
            return
        p = self._find(profile_id)
        if not p:
            return
        if kind == "no_purchase_exit":
            p["no_purchase_exits"] = int(p.get("no_purchase_exits") or 0) + 1
        elif kind == "suspicious":
            p["suspicious_incidents"] = int(p.get("suspicious_incidents") or 0) + 1
        elif kind == "theft":
            p["theft_alerts"] = int(p.get("theft_alerts") or 0) + 1
        self._save()

    def _find(self, profile_id: str) -> Optional[Dict[str, Any]]:
        for p in self._profiles:
            if p.get("id") == profile_id:
                return p
        return None

    def _public_view(self, p: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(p)
        out.pop("embedding", None)
        return out

    def list_public(self, limit: int = 80) -> List[Dict[str, Any]]:
        items = sorted(self._profiles, key=lambda x: str(x.get("last_seen_at") or ""), reverse=True)
        return [self._public_view(p) for p in items[: max(1, min(int(limit or 80), 300))]]

    def list_top_customers(self, limit: int = 20) -> List[Dict[str, Any]]:
        """En çok gelen müşterileri ziyaret sayısı, toplam harcama ve fiş adedine göre sıralar."""
        ranked = sorted(
            self._profiles,
            key=lambda x: (
                int(x.get("visit_count") or 0),
                float(x.get("total_spent") or 0.0),
                int(x.get("receipt_count") or 0),
            ),
            reverse=True,
        )[: max(1, min(int(limit or 20), 100))]
        out: List[Dict[str, Any]] = []
        for idx, p in enumerate(ranked, start=1):
            v = self._public_view(p)
            vc = int(v.get("visit_count") or 0)
            if vc >= 10:
                tier = "🥇 VIP Müşteri"
            elif vc >= 5:
                tier = "🥈 Sadık Müşteri"
            elif vc >= 2:
                tier = "🥉 Düzenli Müşteri"
            else:
                tier = "👤 Yeni Müşteri"
            v["rank"] = idx
            v["loyalty_tier"] = tier
            out.append(v)
        return out


# ----------------------------------------------------------------------
# OTOMATİK SAHNE, KAPI, ZEMİN, MASA, RAF & ÜRÜN ALGILAYICI
# ----------------------------------------------------------------------

class AutoSceneLayoutDetector:
    """Kameradan kapı, zemin, masa/tezgah, raf reyonları, raftaki ürünleri ve temizlik aktivitesini otomatik keşfeder."""

    def __init__(self) -> None:
        self.auto_door_zone: Optional[Dict[str, Any]] = None
        self.auto_outside_zone: Optional[Dict[str, Any]] = None
        self.auto_floor_zone: Optional[Dict[str, Any]] = None
        self.auto_table_zones: List[Dict[str, Any]] = []
        self.auto_shelf_zones: List[Dict[str, Any]] = []
        self.detected_products: List[Dict[str, Any]] = []
        self._product_baselines: Dict[str, np.ndarray] = {}
        self._spawn_xs: List[float] = []
        self._foot_pts: List[Tuple[float, float]] = []
        self._last_discovery_epoch: float = 0.0
        self._prev_clean_gray: Optional[np.ndarray] = None
        self._clean_ref_bgr: Optional[np.ndarray] = None
        self._cleaning_energy: Dict[str, float] = {"floor": 0.0, "tables": 0.0, "outside": 0.0}
        self._cleaning_coverage: Dict[str, np.ndarray] = {
            "floor": np.zeros((4, 6), dtype=np.float32),
            "tables": np.zeros((4, 6), dtype=np.float32),
            "outside": np.zeros((4, 6), dtype=np.float32),
        }
        self._zone_cleanliness: Dict[str, float] = {"floor": 95.0, "tables": 95.0, "outside": 95.0}
        self._debris_spots: Dict[str, int] = {"floor": 0, "tables": 0, "outside": 0}
        self._last_cleaned_at: Dict[str, Optional[str]] = {"floor": None, "tables": None, "outside": None}
        self._cleaning_verified: Dict[str, bool] = {"floor": False, "tables": False, "outside": False}
        self._environment_alerts: List[str] = []

    def set_clean_reference(self, frame_bgr: np.ndarray) -> None:
        """Temiz ortam referans karesini kaydeder (döküntü, dağınıklık ve leke tespiti için)."""
        self._clean_ref_bgr = frame_bgr.copy()
        self._zone_cleanliness = {"floor": 100.0, "tables": 100.0, "outside": 100.0}
        self._debris_spots = {"floor": 0, "tables": 0, "outside": 0}
        self._environment_alerts = []

    def record_track_boundary_point(self, cx_norm: float, cy_norm: float) -> None:
        """İnsanların ilk belirdiği veya kaybolduğu kenar noktalarından kapı konumunu öğrenir."""
        if 0.02 <= cx_norm <= 0.98:
            self._spawn_xs.append(float(cx_norm))
            self._spawn_xs = self._spawn_xs[-60:]

    def record_footpoint(self, fx_norm: float, fy_norm: float) -> None:
        """Yürüyen kişilerin ayak izlerinden gerçek yürünebilir zemin bölgesini öğrenir."""
        if 0.25 <= fy_norm <= 0.99:
            self._foot_pts.append((float(fx_norm), float(fy_norm)))
            self._foot_pts = self._foot_pts[-120:]

    def discover_layout(self, frame_bgr: np.ndarray, *, now_epoch: float = 0.0, force: bool = False) -> Dict[str, Any]:
        """Görüntüden kapı, zemin, masa, raf reyonları ve tekil ürün kutularını otomatik çıkarır."""
        if not force and self._last_discovery_epoch > 0 and (now_epoch - self._last_discovery_epoch) < 12.0:
            return self.get_layout_summary()
        self._last_discovery_epoch = now_epoch or time.time()

        h, w = frame_bgr.shape[:2]
        gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        blur = cv2.GaussianBlur(gray, (5, 5), 0)
        edges = cv2.Canny(blur, 45, 135)
        sobel_x = np.abs(cv2.Sobel(blur, cv2.CV_32F, 1, 0, ksize=3))
        sobel_y = np.abs(cv2.Sobel(blur, cv2.CV_32F, 0, 1, ksize=3))

        # 1) OTOMATİK KAPI TESPİTİ (Dikey kapı kasası kenarları + dış parlaklık kontrastı + geçiş geçmişi)
        n_cols = 16
        col_w = max(1, w // n_cols)
        best_door_col = 11
        best_door_score = -1.0
        for ci in range(2, n_cols - 1):
            x1, x2 = ci * col_w, min(w, (ci + 2) * col_w)
            vert_strength = float(np.mean(sobel_x[int(h * 0.08):int(h * 0.85), x1:x2]))
            lum = float(np.mean(blur[int(h * 0.08):int(h * 0.75), x1:x2])) / 255.0
            # Geçiş (spawn/exit) yoğunluğu bonusu
            center_norm = (x1 + x2) / (2.0 * w)
            traj_bonus = 0.0
            if self._spawn_xs:
                near = sum(1 for sx in self._spawn_xs if abs(sx - center_norm) <= 0.14)
                traj_bonus = (near / len(self._spawn_xs)) * 35.0
            # Kapılar genelde kadrajın sağ veya sol üçte birlik giriş aksındadır
            edge_prior = 6.0 if (center_norm >= 0.58 or center_norm <= 0.38) else 0.0
            score = vert_strength * 0.45 + lum * 12.0 + traj_bonus + edge_prior
            if score > best_door_score:
                best_door_score = score
                best_door_col = ci

        door_cx = min(0.90, max(0.10, (best_door_col + 1) / float(n_cols)))
        outside_side = "right" if door_cx >= 0.5 else "left"
        dx = round(max(0.02, min(0.76, door_cx - 0.11)), 3)
        self.auto_door_zone = {
            "id": "oto-kapi",
            "name": "Otomatik Algılanan Kapı",
            "x": dx,
            "y": 0.08,
            "w": 0.22,
            "h": 0.82,
            "door_line_x": round(door_cx, 3),
            "outside_side": outside_side,
            "auto_detected": True,
        }
        ox = round(min(0.80, door_cx), 3) if outside_side == "right" else 0.0
        self.auto_outside_zone = {
            "id": "oto-dis-kisim",
            "name": "Otomatik Kapı Önü / Dış Geçiş",
            "x": ox,
            "y": 0.10,
            "w": round(max(0.16, 1.0 - ox if outside_side == "right" else max(0.16, door_cx)), 3),
            "h": 0.80,
            "auto_detected": True,
        }

        # 2) OTOMATİK ZEMİN TESPİTİ (Alt yarıdaki düşük kenar yoğunluklu düzlemsel alan + ayak izleri)
        gx, gy = 12, 8
        cw, ch = max(1, w // gx), max(1, h // gy)
        edge_grid = np.zeros((gy, gx), dtype=np.float32)
        horiz_grid = np.zeros((gy, gx), dtype=np.float32)
        for r in range(gy):
            for c in range(gx):
                ys, ye = r * ch, min(h, (r + 1) * ch)
                xs, xe = c * cw, min(w, (c + 1) * cw)
                edge_grid[r, c] = float(np.mean(edges[ys:ye, xs:xe] > 0))
                horiz_grid[r, c] = float(np.mean(sobel_y[ys:ye, xs:xe]))

        floor_cols = [c for c in range(gx) if float(np.mean(edge_grid[5:8, c])) < 0.16]
        if self._foot_pts:
            xs_f = [p[0] for p in self._foot_pts]
            ys_f = [p[1] for p in self._foot_pts]
            fx1 = round(max(0.02, min(xs_f) - 0.06), 3)
            fy1 = round(max(0.45, min(ys_f) - 0.05), 3)
            fx2 = round(min(0.96, max(xs_f) + 0.06), 3)
            self.auto_floor_zone = {
                "id": "oto-zemin",
                "name": "Otomatik Zemin Alanı",
                "x": fx1,
                "y": fy1,
                "w": round(max(0.25, fx2 - fx1), 3),
                "h": round(max(0.22, 0.98 - fy1), 3),
                "auto_detected": True,
            }
        elif floor_cols:
            fx1 = round(min(floor_cols) / float(gx), 3)
            fx2 = round((max(floor_cols) + 1) / float(gx), 3)
            self.auto_floor_zone = {
                "id": "oto-zemin",
                "name": "Otomatik Zemin Alanı",
                "x": fx1,
                "y": 0.58,
                "w": round(max(0.28, fx2 - fx1), 3),
                "h": 0.38,
                "auto_detected": True,
            }
        else:
            self.auto_floor_zone = {
                "id": "oto-zemin",
                "name": "Otomatik Zemin Alanı",
                "x": 0.08,
                "y": 0.58,
                "w": 0.62,
                "h": 0.38,
                "auto_detected": True,
            }

        # 3) OTOMATİK MASA / TEZGAH TESPİTİ (Orta kuşakta yatay kenar baskın düz yüzeyler)
        best_tc = int(np.argmax(np.mean(horiz_grid[3:6, :], axis=0)))
        tx = round(max(0.05, min(0.72, (best_tc - 1) / float(gx))), 3)
        self.auto_table_zones = [
            {
                "id": "oto-masa-1",
                "name": "Otomatik Masa / Kasa Tezgâhı",
                "x": tx,
                "y": 0.38,
                "w": 0.24,
                "h": 0.24,
                "auto_detected": True,
            }
        ]

        # 4) OTOMATİK RAF REYONLARI VE ÜRÜN KUTULARI TESPİTİ (Yüksek doku/kenar yoğunluklu reyonlar)
        shelf_mask = np.zeros((gy, gx), dtype=np.uint8)
        door_c1 = int(self.auto_door_zone["x"] * gx)
        door_c2 = int((self.auto_door_zone["x"] + self.auto_door_zone["w"]) * gx)
        for r in range(0, 6):
            for c in range(gx):
                if door_c1 <= c <= door_c2:
                    continue
                if edge_grid[r, c] >= 0.11:
                    shelf_mask[r, c] = 255

        cnts, _ = cv2.findContours(shelf_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        shelves: List[Dict[str, Any]] = []
        for idx, cnt in enumerate(sorted(cnts, key=cv2.contourArea, reverse=True)[:3]):
            cx_g, cy_g, cw_g, ch_g = cv2.boundingRect(cnt)
            if cw_g * ch_g < 2:
                continue
            shelves.append({
                "id": f"oto-raf-{idx + 1}",
                "name": f"Otomatik Raf Reyonu {idx + 1}",
                "x": round(cx_g / float(gx), 3),
                "y": round(cy_g / float(gy), 3),
                "w": round(min(0.85, max(0.14, cw_g / float(gx))), 3),
                "h": round(min(0.80, max(0.18, ch_g / float(gy))), 3),
                "auto_detected": True,
            })
        if not shelves:
            # Kapının ters tarafını ana raf reyonu olarak ata
            sx_def = 0.05 if outside_side == "right" else 0.36
            shelves = [{
                "id": "oto-raf-1",
                "name": "Otomatik Ana Raf Reyonu",
                "x": sx_def,
                "y": 0.12,
                "w": 0.52,
                "h": 0.56,
                "auto_detected": True,
            }]
        self.auto_shelf_zones = shelves

        # 5) RAFLARDAKİ ÜRÜNLERİ OTOMATİK TESPİT ET (Kontur kutuları + referans imza)
        products: List[Dict[str, Any]] = []
        new_baselines: Dict[str, np.ndarray] = {}
        prod_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        closed_edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, prod_kernel)

        for sz in self.auto_shelf_zones:
            sx1 = max(0, int(sz["x"] * w))
            sy1 = max(0, int(sz["y"] * h))
            sx2 = min(w, int((sz["x"] + sz["w"]) * w))
            sy2 = min(h, int((sz["y"] + sz["h"]) * h))
            if sx2 - sx1 < 16 or sy2 - sy1 < 16:
                continue
            roi_e = closed_edges[sy1:sy2, sx1:sx2]
            p_cnts, _ = cv2.findContours(roi_e, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            slot_idx = 0
            for pc in sorted(p_cnts, key=cv2.contourArea, reverse=True):
                px, py, pw, ph = cv2.boundingRect(pc)
                area = pw * ph
                if area < 140 or area > ((sx2 - sx1) * (sy2 - sy1) * 0.65):
                    continue
                if pw < 10 or ph < 10:
                    continue
                slot_idx += 1
                if slot_idx > 14:
                    break
                gx1, gy1 = sx1 + px, sy1 + py
                pid = f"{sz['id']}-urun-{slot_idx}"
                patch = cv2.resize(blur[gy1:gy1 + ph, gx1:gx1 + pw], (24, 24))
                new_baselines[pid] = patch
                products.append({
                    "id": pid,
                    "shelf_id": sz["id"],
                    "shelf_name": sz["name"],
                    "x": round(gx1 / float(w), 4),
                    "y": round(gy1 / float(h), 4),
                    "w": round(pw / float(w), 4),
                    "h": round(ph / float(h), 4),
                })

        self.detected_products = products
        if new_baselines:
            self._product_baselines = new_baselines
        return self.get_layout_summary()

    def check_stolen_or_taken_products(
        self,
        frame_bgr: np.ndarray,
        active_person_boxes: List[Tuple[int, int, int, int]],
        depletion_threshold: float = 20.0,
    ) -> List[Dict[str, Any]]:
        """Otomatik tespit edilen ürün yuvalarından eksilen (raftan alınan) ürünleri bulur."""
        if not self.detected_products or not self._product_baselines:
            return []
        h, w = frame_bgr.shape[:2]
        gray = cv2.GaussianBlur(cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY), (5, 5), 0)
        taken: List[Dict[str, Any]] = []

        for prod in self.detected_products:
            pid = prod["id"]
            base = self._product_baselines.get(pid)
            if base is None:
                continue
            x1 = max(0, int(prod["x"] * w))
            y1 = max(0, int(prod["y"] * h))
            x2 = min(w, x1 + max(8, int(prod["w"] * w)))
            y2 = min(h, y1 + max(8, int(prod["h"] * h)))
            pbox = (x1, y1, x2 - x1, y2 - y1)
            # Kişi şu an ürünün tam önünü kapatıyorsa el çekilene kadar bekle
            if any(_boxes_overlap_or_near(pb, pbox, pad=4) for pb in active_person_boxes):
                continue
            cur_patch = cv2.resize(gray[y1:y2, x1:x2], (24, 24))
            base_norm = base.astype(np.float32) - float(np.mean(base))
            cur_norm = cur_patch.astype(np.float32) - float(np.mean(cur_patch))
            diff_score = float(np.mean(np.abs(cur_norm - base_norm)))
            if diff_score >= depletion_threshold:
                taken.append({
                    **prod,
                    "depletion_score": round(diff_score, 2),
                })
                # Tekrar aynı ürün için üst üste tetiklenmemesi için referansı güncelle
                self._product_baselines[pid] = cur_patch
        return taken

    def update_cleaning_activity(
        self,
        gray_frame: np.ndarray,
        *,
        frame_bgr: Optional[np.ndarray] = None,
        timestamp_str: str = "",
    ) -> Dict[str, Any]:
        """Gelişmiş ortam temizliği ve temizlik hareketi algılayıcı:
        - Zemin, masa ve dış girişte süpürme/silme kapsama alanını (6x4 alt ızgara) ölçer.
        - Temiz referansa göre zeminde/masada kalan döküntü, çöp, mama dağılması veya dağınıklığı tespit eder.
        - Genel Ortam Temizlik Puanı (0-100) ve temizlik doğrulaması üretir.
        """
        h, w = gray_frame.shape[:2]
        if frame_bgr is not None and self._clean_ref_bgr is None:
            self._clean_ref_bgr = frame_bgr.copy()

        if self._prev_clean_gray is None or self._prev_clean_gray.shape != gray_frame.shape:
            self._prev_clean_gray = gray_frame.copy()
            return self.get_cleaning_summary()

        diff = cv2.absdiff(gray_frame, self._prev_clean_gray)
        self._prev_clean_gray = gray_frame.copy()

        zone_map = {
            "floor": ("Zemin", self.auto_floor_zone),
            "tables": ("Masalar", self.auto_table_zones[0] if self.auto_table_zones else None),
            "outside": ("Dış Giriş", self.auto_outside_zone),
        }
        active_now: List[str] = []
        alerts: List[str] = []

        for key, (label, z) in zone_map.items():
            if not z:
                continue
            x1 = max(0, int(z["x"] * w))
            y1 = max(0, int(z["y"] * h))
            x2 = min(w, int((z["x"] + z["w"]) * w))
            y2 = min(h, int((z["y"] + z["h"]) * h))
            if x2 <= x1 + 6 or y2 <= y1 + 6:
                continue

            roi_diff = diff[y1:y2, x1:x2]
            ratio = float(np.mean(roi_diff > 18))

            # 1) Süpürme / silme hareketi ve kapsama (coverage) ızgarası
            cov = self._cleaning_coverage[key]
            if 0.03 <= ratio <= 0.60:
                self._cleaning_energy[key] = min(100.0, self._cleaning_energy[key] + ratio * 55.0)
                active_now.append(key)
                cell_motion = cv2.resize((roi_diff > 18).astype(np.float32), (6, 4), interpolation=cv2.INTER_AREA)
                cov[:] = np.clip(cov + (cell_motion > 0.06).astype(np.float32) * 0.45, 0.0, 1.0)
            else:
                self._cleaning_energy[key] = max(0.0, self._cleaning_energy[key] * 0.94)
                cov[:] = np.clip(cov * 0.992, 0.0, 1.0)

            cov_pct = float(np.mean(cov >= 0.45)) * 100.0
            if self._cleaning_energy[key] >= 22.0 and cov_pct >= 18.0:
                self._cleaning_verified[key] = True
                if timestamp_str:
                    self._last_cleaned_at[key] = timestamp_str

            # 2) Ortam temizliği / döküntü / dağınıklık analizi (sakin karede referansa göre)
            if frame_bgr is not None and self._clean_ref_bgr is not None and ratio < 0.04:
                ref_resized = (
                    self._clean_ref_bgr
                    if self._clean_ref_bgr.shape[:2] == (h, w)
                    else cv2.resize(self._clean_ref_bgr, (w, h))
                )
                ref_roi = cv2.GaussianBlur(ref_resized[y1:y2, x1:x2], (5, 5), 0)
                cur_roi = cv2.GaussianBlur(frame_bgr[y1:y2, x1:x2], (5, 5), 0)
                # Aydınlanma normalize fark (gölge/güneş değişimini eler, fiziksel döküntü/çöp/lekeyi tutar)
                ref_f = ref_roi.astype(np.float32) - np.mean(ref_roi, axis=(0, 1), keepdims=True)
                cur_f = cur_roi.astype(np.float32) - np.mean(cur_roi, axis=(0, 1), keepdims=True)
                clutter_map = np.mean(np.abs(cur_f - ref_f), axis=2)
                clutter_mask = (clutter_map > 26.0).astype(np.uint8) * 255
                clutter_ratio = float(np.mean(clutter_mask > 0))
                cnts, _ = cv2.findContours(clutter_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                spots = sum(1 for c in cnts if 12 <= cv2.contourArea(c) <= 1800)
                self._debris_spots[key] = int(spots)

                # Temizlik puanı (100 = tertemiz, döküntü ve lekeler puan düşürür)
                penalty = min(85.0, clutter_ratio * 240.0 + spots * 4.5)
                score = round(max(10.0, min(100.0, 100.0 - penalty)), 1)
                self._zone_cleanliness[key] = round(0.75 * self._zone_cleanliness[key] + 0.25 * score, 1)
                if self._zone_cleanliness[key] < 72.0:
                    alerts.append(f"{label} temizlik/dağınıklık kontrolü gerekli (%{self._zone_cleanliness[key]:.0f} · {spots} nokta)")

        self._environment_alerts = alerts
        return {
            **self.get_cleaning_summary(),
            "active_zones": active_now,
        }

    def mark_tool_cleaning(self, zone_key: str = "floor", timestamp_str: str = "", confidence: float = 0.85) -> None:
        """Süpürge/paspas/silme aracı kamera tarafından doğrulandığında ilgili bölgenin temizlik durumunu günceller."""
        if zone_key not in self._cleaning_energy:
            zone_key = "floor"
        boost = max(18.0, min(45.0, float(confidence) * 40.0))
        self._cleaning_energy[zone_key] = min(100.0, self._cleaning_energy[zone_key] + boost)
        cov = self._cleaning_coverage[zone_key]
        cov[:] = np.clip(np.maximum(cov, 0.55), 0.0, 1.0)
        self._cleaning_verified[zone_key] = True
        if timestamp_str:
            self._last_cleaned_at[zone_key] = timestamp_str
        self._zone_cleanliness[zone_key] = round(min(100.0, max(self._zone_cleanliness[zone_key], 90.0)), 1)

    def get_cleaning_summary(self) -> Dict[str, Any]:
        env_score = round(
            self._zone_cleanliness["floor"] * 0.50
            + self._zone_cleanliness["tables"] * 0.30
            + self._zone_cleanliness["outside"] * 0.20,
            1,
        )
        if env_score >= 88.0:
            grade = "✨ Mükemmel (Tertemiz)"
        elif env_score >= 74.0:
            grade = "✅ Temiz / İyi"
        elif env_score >= 58.0:
            grade = "⚠️ Kontrol Gerekli"
        else:
            grade = "🧹 Kirli / Dağınık — Temizlik Gerekli"
        return {
            "environment_cleanliness_score": env_score,
            "environment_grade": grade,
            "environment_alerts": list(self._environment_alerts),
            "zone_cleanliness": dict(self._zone_cleanliness),
            "debris_spots": dict(self._debris_spots),
            "coverage_pct": {
                k: round(float(np.mean(v >= 0.45)) * 100.0, 1)
                for k, v in self._cleaning_coverage.items()
            },
            "cleaning_verified": dict(self._cleaning_verified),
            "floor_cleaning_score": round(self._cleaning_energy["floor"], 1),
            "tables_cleaning_score": round(self._cleaning_energy["tables"], 1),
            "outside_cleaning_score": round(self._cleaning_energy["outside"], 1),
            "last_cleaned_at": dict(self._last_cleaned_at),
        }

    def get_layout_summary(self) -> Dict[str, Any]:
        return {
            "door_zone": self.auto_door_zone,
            "outside_zone": self.auto_outside_zone,
            "floor_zone": self.auto_floor_zone,
            "table_zones": list(self.auto_table_zones),
            "shelf_zones": list(self.auto_shelf_zones),
            "detected_products_count": len(self.detected_products),
            "detected_products": list(self.detected_products[:24]),
            "cleaning": self.get_cleaning_summary(),
        }


# ----------------------------------------------------------------------
# PTZ / OYNAR BAŞLIKLI KAMERA OTOMATİK BÖLGE GÜNCELLEYİCİ
# ----------------------------------------------------------------------

class PTZZoneTracker:
    """Oynar başlıklı kameranın kaymasını/dönmesini algılar ve tüm bölgeleri homografi ile günceller."""

    def __init__(self, max_features: int = 320, pan_shift_px_threshold: float = 4.5) -> None:
        self.orb = cv2.ORB_create(nfeatures=max_features)
        self.matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
        self.pan_shift_px_threshold = float(pan_shift_px_threshold)

        self._ref_gray: Optional[np.ndarray] = None
        self._ref_kp: Any = None
        self._ref_des: Any = None
        self._prev_gray: Optional[np.ndarray] = None

        self._is_panning = False
        self._pan_settle_frames = 0
        self._last_dx = 0.0
        self._last_dy = 0.0
        self._total_shift_x = 0.0
        self._total_shift_y = 0.0
        self._homography: np.ndarray = np.eye(3, dtype=np.float64)
        self._tracking_confidence = 1.0
        self._recalibration_count = 0
        self._last_recalibrated_at: Optional[float] = None

    def reset_reference(self, gray: np.ndarray, *, now_epoch: Optional[float] = None) -> None:
        self._ref_gray = gray.copy()
        self._prev_gray = gray.copy()
        self._ref_kp, self._ref_des = self.orb.detectAndCompute(self._ref_gray, None)
        self._homography = np.eye(3, dtype=np.float64)
        self._total_shift_x = 0.0
        self._total_shift_y = 0.0
        self._is_panning = False
        self._pan_settle_frames = 0
        self._tracking_confidence = 1.0
        self._recalibration_count += 1
        self._last_recalibrated_at = now_epoch or time.time()

    def update(self, gray: np.ndarray, *, now_epoch: Optional[float] = None) -> Dict[str, Any]:
        """Yeni karede kamera hareketini ve referansa göre kaymayı hesaplar."""
        if self._ref_gray is None or self._prev_gray is None:
            self.reset_reference(gray, now_epoch=now_epoch)
            return self.status()

        # 1) Ardışık kareler arasında hızlı faz korelasyonu (kamera şu an dönüyor mu?)
        try:
            (dx, dy), resp = cv2.phaseCorrelate(
                np.float32(self._prev_gray),
                np.float32(gray),
            )
        except Exception:
            dx, dy, resp = 0.0, 0.0, 0.0

        self._prev_gray = gray.copy()
        self._last_dx = float(dx)
        self._last_dy = float(dy)
        step_mag = math.hypot(dx, dy)

        if step_mag >= self.pan_shift_px_threshold and resp >= 0.25:
            self._is_panning = True
            self._pan_settle_frames = 0
            return self.status()

        if self._is_panning:
            self._pan_settle_frames += 1
            if self._pan_settle_frames < 3:
                return self.status()
            # Kamera durdu: yeni açıya göre ORB + RANSAC homografisini hesapla
            self._is_panning = False
            self._pan_settle_frames = 0
            self._compute_homography_to_reference(gray, now_epoch=now_epoch)
            return self.status()

        # Periyodik küçük kayma kontrolü (her çağrıda hızlı değilse bile güvenli)
        if step_mag >= 1.2 and resp >= 0.35:
            self._compute_homography_to_reference(gray, now_epoch=now_epoch)

        return self.status()

    def _compute_homography_to_reference(self, gray: np.ndarray, *, now_epoch: Optional[float] = None) -> None:
        if self._ref_des is None or len(self._ref_des) < 8:
            self.reset_reference(gray, now_epoch=now_epoch)
            return
        try:
            kp2, des2 = self.orb.detectAndCompute(gray, None)
            if des2 is None or len(des2) < 8:
                self._tracking_confidence = 0.2
                return
            matches = self.matcher.match(self._ref_des, des2)
            matches = sorted(matches, key=lambda m: m.distance)[:80]
            if len(matches) < 10:
                # Kamera tamamen farklı bir yöne dönmüş -> yeni referans kabul et
                self._tracking_confidence = 0.3
                return

            src_pts = np.float32([self._ref_kp[m.queryIdx].pt for m in matches]).reshape(-1, 1, 2)
            dst_pts = np.float32([kp2[m.trainIdx].pt for m in matches]).reshape(-1, 1, 2)
            H, mask = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, 5.0)
            if H is not None and mask is not None:
                inliers = int(mask.sum())
                conf = inliers / max(1, len(matches))
                if conf >= 0.35:
                    self._homography = H
                    self._tracking_confidence = round(min(1.0, conf), 3)
                    # Merkez kaymasını hesapla
                    h, w = gray.shape[:2]
                    center = np.array([[[w / 2.0, h / 2.0]]], dtype=np.float32)
                    shifted = cv2.perspectiveTransform(center, H)
                    self._total_shift_x = round(float(shifted[0, 0, 0] - w / 2.0), 2)
                    self._total_shift_y = round(float(shifted[0, 0, 1] - h / 2.0), 2)
                else:
                    self._tracking_confidence = round(conf, 3)
        except Exception:
            self._tracking_confidence = 0.3

    def transform_zone(self, zone: Dict[str, Any], frame_w: int, frame_h: int) -> Dict[str, Any]:
        """Normalleştirilmiş bir bölgeyi (x,y,w,h) güncel kamera açısına göre dönüştürür."""
        z = dict(zone)
        if np.allclose(self._homography, np.eye(3), atol=1e-2) or self._tracking_confidence < 0.35:
            return z

        x1 = float(zone.get("x", 0.0)) * frame_w
        y1 = float(zone.get("y", 0.0)) * frame_h
        x2 = x1 + float(zone.get("w", 0.2)) * frame_w
        y2 = y1 + float(zone.get("h", 0.2)) * frame_h
        corners = np.array([[[x1, y1]], [[x2, y1]], [[x2, y2]], [[x1, y2]]], dtype=np.float32)
        try:
            proj = cv2.perspectiveTransform(corners, self._homography).reshape(-1, 2)
            nx1 = max(0.0, min(0.95, float(proj[:, 0].min()) / frame_w))
            ny1 = max(0.0, min(0.95, float(proj[:, 1].min()) / frame_h))
            nx2 = max(nx1 + 0.04, min(1.0, float(proj[:, 0].max()) / frame_w))
            ny2 = max(ny1 + 0.04, min(1.0, float(proj[:, 1].max()) / frame_h))
            z["x"] = round(nx1, 4)
            z["y"] = round(ny1, 4)
            z["w"] = round(nx2 - nx1, 4)
            z["h"] = round(ny2 - ny1, 4)
            z["ptz_adjusted"] = True
        except Exception:
            pass
        return z

    def status(self) -> Dict[str, Any]:
        return {
            "is_panning": bool(self._is_panning),
            "shift_x_px": self._total_shift_x,
            "shift_y_px": self._total_shift_y,
            "last_dx_px": round(self._last_dx, 2),
            "last_dy_px": round(self._last_dy, 2),
            "tracking_confidence": round(float(self._tracking_confidence), 3),
            "recalibration_count": int(self._recalibration_count),
            "last_recalibrated_at": self._last_recalibrated_at,
        }


# ----------------------------------------------------------------------
# POŞET (BAG) TESPİTİ
# ----------------------------------------------------------------------

def detect_bags_in_frame(
    frame_bgr: np.ndarray,
    hsv_low: Tuple[int, int, int] = (0, 0, 195),
    hsv_high: Tuple[int, int, int] = (179, 58, 255),
    min_area: int = 120,
    max_area: int = 6500,
) -> List[Tuple[int, int, int, int]]:
    """Kare içinde poşet adayı (açık renkli / alışveriş poşeti) dikdörtgenlerini bulur."""
    hsv = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array(hsv_low, dtype=np.uint8), np.array(hsv_high, dtype=np.uint8))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    bags: List[Tuple[int, int, int, int]] = []
    for cnt in contours:
        area = cv2.contourArea(cnt)
        if area < min_area or area > max_area:
            continue
        x, y, w, h = cv2.boundingRect(cnt)
        aspect = w / max(1.0, float(h))
        if 0.3 <= aspect <= 2.6:
            bags.append((x, y, w, h))
    return bags


def _box_center(box: Tuple[int, int, int, int]) -> Tuple[float, float]:
    x, y, w, h = box
    return (x + w / 2.0, y + h / 2.0)


def _boxes_overlap_or_near(
    person_box: Tuple[int, int, int, int],
    bag_box: Tuple[int, int, int, int],
    pad: int = 18,
) -> bool:
    px, py, pw, ph = person_box
    bx, by, bw, bh = bag_box
    return not (
        bx + bw < px - pad
        or bx > px + pw + pad
        or by + bh < py - pad
        or by > py + ph + pad
    )


# ----------------------------------------------------------------------
# GÖRÜNTÜ KALİTESİ & KAMERA KAPATMA / MÜDAHALE ALGILAMA
# ----------------------------------------------------------------------

def assess_frame_quality(frame_bgr: np.ndarray) -> Dict[str, Any]:
    """Kare parlaklık, kontrast ve kamera lensi kapatılma/engelleme durumunu analiz eder."""
    if frame_bgr is None or frame_bgr.size == 0:
        return {"mean_luma": 0.0, "contrast_std": 0.0, "lighting_quality": "Bilinmiyor", "tamper_suspected": False}
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    mean_luma = float(np.mean(gray))
    contrast_std = float(np.std(gray))
    edges = cv2.Canny(gray, 40, 120)
    edge_density = float(np.mean(edges > 0))
    if mean_luma < 42.0:
        lighting = "Düşük Işık"
    elif mean_luma > 228.0:
        lighting = "Aşırı Parlak"
    else:
        lighting = "İyi"
    tamper = bool(contrast_std < 6.0 and edge_density < 0.004)
    return {
        "mean_luma": round(mean_luma, 1),
        "contrast_std": round(contrast_std, 1),
        "edge_density": round(edge_density, 4),
        "lighting_quality": lighting,
        "tamper_suspected": tamper,
    }


# ----------------------------------------------------------------------
# SÜPÜRGE / PASPAS / SİLME (TEMİZLİK ARACI) ALGILAMA — ÇOKLU İPUCU
# ----------------------------------------------------------------------

def _count_oscillations(values: List[float], min_step: float = 3.0) -> Tuple[int, float]:
    """Ardışık x konumlarındaki ileri-geri salınım sayısını ve toplam süpürme genişliğini döndürür."""
    if len(values) < 4:
        return 0, 0.0
    diffs = [values[i] - values[i - 1] for i in range(1, len(values)) if abs(values[i] - values[i - 1]) >= min_step]
    if len(diffs) < 2:
        return 0, float(max(values) - min(values))
    sign_changes = sum(1 for i in range(1, len(diffs)) if (diffs[i] > 0) != (diffs[i - 1] > 0))
    return sign_changes, float(max(values) - min(values))


def analyze_cleaning_tool_near_person(
    frame_bgr: np.ndarray,
    fg_mask: Optional[np.ndarray],
    person_box: Tuple[int, int, int, int],
    *,
    lower_motion_xs: Optional[List[float]] = None,
    mid_motion_xs: Optional[List[float]] = None,
    stationary_person: bool = True,
) -> Dict[str, Any]:
    """Kişinin yanında süpürge, paspas, elektrikli süpürge veya silme hareketi olup olmadığını çoklu ipucu ile tespit eder.

    İpucu 1: CLAHE kontrastlı çok eşikli Hough çizgisi (uzun sap) + zemin ucunda süpürge/paspas başlığı.
    İpucu 2: Zemin seviyesinde ileri-geri süpürme/paspaslama salınımı + yatay zemin aparatı konturu.
    İpucu 3: Masa/tezgah hizasında tekrarlı silme hareketi.
    """
    h, w = frame_bgr.shape[:2]
    px, py, pw, ph = person_box
    pad_x = max(24, int(pw * 0.70))
    pad_y = max(14, int(ph * 0.22))
    x1 = max(0, px - pad_x)
    y1 = max(0, py - pad_y)
    x2 = min(w, px + pw + pad_x)
    y2 = min(h, py + ph + pad_y)
    if x2 - x1 < 20 or y2 - y1 < 28:
        return {"detected": False, "tool_type": None, "confidence": 0.0}

    roi = frame_bgr[y1:y2, x1:x2]
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    try:
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))
        enhanced = clahe.apply(gray)
    except Exception:
        enhanced = gray

    edges_soft = cv2.Canny(enhanced, 38, 115)
    edges_sharp = cv2.Canny(gray, 55, 150)
    edges = cv2.bitwise_or(edges_soft, edges_sharp)

    roi_fg = None
    if fg_mask is not None and fg_mask.shape[:2] == (h, w):
        roi_fg = fg_mask[y1:y2, x1:x2]
        dil = cv2.dilate(roi_fg, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))
        edges_masked = cv2.bitwise_and(edges, dil)
    else:
        edges_masked = edges

    # İpucu 1: Uzun saplı süpürge / paspas çizgisi + gerçek yatay başlık kenarı
    lines = cv2.HoughLinesP(
        edges_masked,
        rho=1,
        theta=np.pi / 180.0,
        threshold=28,
        minLineLength=max(32, int(ph * 0.46)),
        maxLineGap=8,
    )
    if lines is not None:
        segments = np.reshape(lines, (-1, 4))
        for lx1, ly1, lx2, ly2 in segments:
            upper, lower = sorted(((int(lx1), int(ly1)), (int(lx2), int(ly2))), key=lambda xy: xy[1])
            dx, dy = abs(lower[0] - upper[0]), lower[1] - upper[1]
            length = math.hypot(dx, dy)
            angle = math.degrees(math.atan2(dy, max(1, dx)))
            if length < max(32, ph * 0.46) or not 20 <= angle <= 76:
                continue
            grip_x, grip_y = x1 + upper[0], y1 + upper[1]
            tip_x, tip_y = x1 + lower[0], y1 + lower[1]
            if not (px - pw * 0.35 <= grip_x <= px + pw * 1.35 and py + ph * 0.16 <= grip_y <= py + ph * 0.80):
                continue
            if tip_y < py + ph * 0.68:
                continue
            # Bacak/gövde ortasındaki dikey kıyafet kenarlarını süpürge sapı sanma
            if px + pw * 0.18 <= tip_x <= px + pw * 0.82 and length < ph * 0.65:
                continue

            # Statik raf/kapı çizgilerini elemek için sap boyunca yeterli hareketli piksel olmalı
            if roi_fg is not None:
                n_pts = 10
                xs = np.linspace(upper[0], lower[0], n_pts).astype(int)
                ys = np.linspace(upper[1], lower[1], n_pts).astype(int)
                xs = np.clip(xs, 0, roi_fg.shape[1] - 1)
                ys = np.clip(ys, 0, roi_fg.shape[0] - 1)
                fg_ratio = float(np.mean(roi_fg[ys, xs] > 0))
                if fg_ratio < 0.40:
                    continue

            radius = max(8, round(pw * 0.34))
            head_edges = edges_masked[
                max(0, lower[1] - 6):lower[1] + 10,
                max(0, lower[0] - radius):lower[0] + radius + 1,
            ]
            has_head_edges = (
                head_edges.size > 0
                and int(np.count_nonzero(head_edges, axis=1).max()) >= max(8, round(pw * 0.25))
            )
            if has_head_edges:
                conf = min(0.98, 0.72 + (length / max(1.0, float(ph))) * 0.22)
                return {"detected": True, "tool_type": "broom", "confidence": round(conf, 2)}

    # İpucu 2: Zemin seviyesinde ileri-geri süpürme / paspas salınımı (yalnızca kişi yürüyüp geçmiyorsa)
    if stationary_person and lower_motion_xs and len(lower_motion_xs) >= 5:
        osc, span = _count_oscillations(lower_motion_xs, min_step=max(3.0, pw * 0.08))
        if osc >= 2 and span >= max(10.0, pw * 0.28):
            return {"detected": True, "tool_type": "sweeping_motion", "confidence": min(0.90, 0.62 + osc * 0.08)}

    # İpucu 3: Masa/tezgah seviyesinde tekrarlı silme hareketi
    if stationary_person and mid_motion_xs and len(mid_motion_xs) >= 6:
        osc_m, span_m = _count_oscillations(mid_motion_xs, min_step=max(3.0, pw * 0.08))
        if osc_m >= 3 and span_m >= max(10.0, pw * 0.26):
            return {"detected": True, "tool_type": "wiping", "confidence": min(0.86, 0.58 + osc_m * 0.07)}

    return {"detected": False, "tool_type": None, "confidence": 0.0}


def detect_broom_or_mop_near_person(
    frame_bgr: np.ndarray,
    fg_mask: Optional[np.ndarray],
    person_box: Tuple[int, int, int, int],
) -> bool:
    """Kişinin yanında/elinde uzun düz saplı süpürge veya paspas olup olmadığını çoklu ipucu ile tespit eder."""
    return bool(analyze_cleaning_tool_near_person(frame_bgr, fg_mask, person_box)["detected"])


# ----------------------------------------------------------------------
# ÇOKLU KİŞİ TAKİBİ, KAPI ÇİZGİSİ SAYIMI & DURUM MAKİNESİ
# ----------------------------------------------------------------------

@dataclass
class TrackedPerson:
    track_id: int
    box: Tuple[int, int, int, int]
    centroid: Tuple[float, float]
    prev_centroid: Tuple[float, float]
    first_seen_epoch: float
    last_seen_epoch: float
    missed_frames: int = 0
    is_staff: bool = False
    staff_id: Optional[str] = None
    staff_name: Optional[str] = None
    staff_score: float = 0.0
    holding_broom: bool = False
    broom_frames: int = 0
    cleaning_tool_type: Optional[str] = None
    cleaning_confidence: float = 0.0
    lower_motion_xs: List[float] = field(default_factory=list)
    mid_motion_xs: List[float] = field(default_factory=list)
    velocity: Tuple[float, float] = (0.0, 0.0)
    dwell_seconds: float = 0.0
    reclassified_as_staff: bool = False
    carrying_bag: bool = False
    entered_with_bag: bool = False
    bag_frames: int = 0
    bag_handover_detected: bool = False
    bag_handover_epoch: Optional[float] = None
    bag_handover_at: Optional[str] = None
    bag_handover_snapshot_rel: Optional[str] = None
    bag_handover_clip_rel: Optional[str] = None
    bag_handover_offset_sec: Optional[int] = None
    touched_shelf: bool = False
    shelf_ids: List[str] = field(default_factory=list)
    counted_entry: bool = False
    counted_exit: bool = False
    has_receipt: bool = False
    last_side: Optional[str] = None  # "outside" | "inside"
    embedding: Optional[np.ndarray] = None
    customer_profile_id: Optional[str] = None
    customer_label: Optional[str] = None
    ever_inside: bool = False
    outside_frames: int = 0
    inside_frames: int = 0
    shelf_reach_frames: int = 0
    shelf_reach_count: int = 0
    currently_reaching_shelf: bool = False
    pre_exit_beep_sent: bool = False
    suspicion_alert_sent: bool = False
    suspicion_score: float = 0.0
    suspicion_reasons: List[str] = field(default_factory=list)


class AutoStaffLearner:
    """Sık ve uzun süre içeride kalan, fiş almayan tekrarlı kişileri otomatik çalışan olarak öğrenir."""

    def __init__(
        self,
        candidates_path: Path,
        *,
        similarity_threshold: float = 0.78,
        min_dwell_to_observe_sec: float = 45.0,
        promote_dwell_sec: float = 480.0,
        promote_sessions: int = 2,
        single_session_promote_sec: float = 600.0,
    ) -> None:
        self.candidates_path = Path(candidates_path)
        self.similarity_threshold = float(similarity_threshold)
        self.min_dwell_to_observe_sec = float(min_dwell_to_observe_sec)
        self.promote_dwell_sec = float(promote_dwell_sec)
        self.promote_sessions = int(promote_sessions)
        self.single_session_promote_sec = float(single_session_promote_sec)
        self._candidates: List[Dict[str, Any]] = self._load()
        self._track_state: Dict[int, Dict[str, Any]] = {}

    def _load(self) -> List[Dict[str, Any]]:
        if not self.candidates_path.is_file():
            return []
        try:
            raw = json.loads(self.candidates_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, list) else []
        except Exception:
            return []

    def _save(self) -> None:
        try:
            self.candidates_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.candidates_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._candidates[-40:], ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.candidates_path)
        except Exception as exc:
            logger.debug("Oto-çalışan adayları kaydedilemedi: %s", exc)

    def observe_track(
        self,
        tr: TrackedPerson,
        *,
        now_epoch: float,
        timestamp_str: str = "",
        photo_rel: Optional[str] = None,
        staff_bank: Optional[StaffReIDBank] = None,
    ) -> Optional[Dict[str, Any]]:
        if tr.is_staff or tr.has_receipt or tr.holding_broom:
            return None
        if tr.dwell_seconds < self.min_dwell_to_observe_sec or tr.embedding is None:
            return None
        vec = tr.embedding.astype(np.float32)
        norm = float(np.linalg.norm(vec))
        if norm < 1e-6:
            return None
        vec = vec / norm

        day_s = str(timestamp_str or "")[:10] or "unknown"
        tstate = self._track_state.get(tr.track_id)
        if tstate is None:
            tstate = {"last_dwell": 0.0, "candidate_id": None}
            self._track_state[tr.track_id] = tstate
            if len(self._track_state) > 200:
                oldest = next(iter(self._track_state))
                self._track_state.pop(oldest, None)

        dwell_delta = max(0.0, float(tr.dwell_seconds) - float(tstate["last_dwell"]))
        is_new_session = tstate["candidate_id"] is None
        cand: Optional[Dict[str, Any]] = None
        if tstate["candidate_id"]:
            cand = next((c for c in self._candidates if c.get("id") == tstate["candidate_id"]), None)

        if cand is None:
            best_c = None
            best_sim = 0.0
            for c in self._candidates:
                if c.get("promoted"):
                    continue
                cv_vec = np.array(c.get("embedding") or [], dtype=np.float32)
                if cv_vec.size == vec.size:
                    sim = cosine_similarity(vec, cv_vec)
                    if sim > best_sim:
                        best_sim = sim
                        best_c = c
            if best_c is not None and best_sim >= self.similarity_threshold:
                cand = best_c
            else:
                cand = {
                    "id": f"ast_{uuid.uuid4().hex[:8]}",
                    "embedding": [round(float(x), 6) for x in vec],
                    "total_dwell_sec": 0.0,
                    "sessions_count": 0,
                    "days_seen": [],
                    "last_seen_at": timestamp_str,
                    "promoted": False,
                    "staff_id": None,
                }
                self._candidates.append(cand)

        tstate["candidate_id"] = cand["id"]
        tstate["last_dwell"] = float(tr.dwell_seconds)
        if is_new_session:
            cand["sessions_count"] = int(cand.get("sessions_count") or 0) + 1
        cand["total_dwell_sec"] = round(float(cand.get("total_dwell_sec") or 0.0) + dwell_delta, 2)
        if day_s not in (cand.get("days_seen") or []):
            cand.setdefault("days_seen", []).append(day_s)
        cand["last_seen_at"] = timestamp_str or cand.get("last_seen_at", "")

        old_v = np.array(cand["embedding"], dtype=np.float32)
        merged = 0.85 * old_v + 0.15 * vec
        mn = float(np.linalg.norm(merged))
        if mn > 1e-6:
            cand["embedding"] = [round(float(x), 6) for x in (merged / mn)]

        tot_dwell = float(cand["total_dwell_sec"])
        sess_cnt = int(cand["sessions_count"])
        should_promote = (
            not cand.get("promoted")
            and staff_bank is not None
            and (
                (tot_dwell >= self.promote_dwell_sec and sess_cnt >= self.promote_sessions)
                or tot_dwell >= self.single_session_promote_sec
            )
        )
        if should_promote:
            existing_auto = sum(1 for p in staff_bank.list_public() if p.get("auto_learned") or str(p.get("name", "")).startswith("Oto-Çalışan"))
            label = f"Oto-Çalışan #{existing_auto + 1}"
            enrolled = staff_bank.enroll(
                name=label,
                embedding=np.array(cand["embedding"], dtype=np.float32),
                role="oto-personel",
                timestamp=timestamp_str,
                photo_rel=photo_rel,
                auto_learned=True,
            )
            if enrolled:
                cand["promoted"] = True
                cand["staff_id"] = enrolled["id"]
                tr.is_staff = True
                tr.staff_id = enrolled["id"]
                tr.staff_name = enrolled["name"]
                tr.staff_score = 0.90
                self._save()
                return enrolled
        if is_new_session or dwell_delta >= 30.0:
            self._save()
        return None


class PersonAndBagTracker:
    """MOG2 + centroid/mesafe tabanlı kişi takibi, poşet eşleştirme ve kapı geçiş yönü sayımı."""

    def __init__(
        self,
        *,
        staff_bank: StaffReIDBank,
        door_line_x_norm: float = 0.66,
        outside_side: str = "right",
        min_person_area: int = 900,
        max_missed_frames: int = 8,
        match_distance_px: float = 75.0,
    ) -> None:
        self.staff_bank = staff_bank
        self.door_line_x_norm = float(door_line_x_norm)
        self.outside_side = "left" if outside_side == "left" else "right"
        self.min_person_area = int(min_person_area)
        self.max_missed_frames = int(max_missed_frames)
        self.match_distance_px = float(match_distance_px)

        self.bg_subtractor = cv2.createBackgroundSubtractorMOG2(
            history=250,
            varThreshold=28,
            detectShadows=True,
        )
        self._next_id = 1
        self.tracks: Dict[int, TrackedPerson] = {}
        self._prev_mean_luma: Optional[float] = None
        self._flicker_cooldown: int = 0
        self._recent_entry_records: List[Dict[str, Any]] = []
        self._recent_exit_records: List[Dict[str, Any]] = []
        self.door_hysteresis_norm: float = 0.04
        self.crossing_cooldown_sec: float = 5.0

    def _side_of_door(self, cx: float, frame_w: int, prev_side: Optional[str] = None) -> str:
        line_x = self.door_line_x_norm * frame_w
        band = self.door_hysteresis_norm * frame_w if prev_side is not None else 0.0
        if self.outside_side == "right":
            if prev_side == "inside" and cx < line_x + band:
                return "inside"
            if prev_side == "outside" and cx > line_x - band:
                return "outside"
            return "outside" if cx >= line_x else "inside"
        if prev_side == "inside" and cx > line_x - band:
            return "inside"
        if prev_side == "outside" and cx < line_x + band:
            return "outside"
        return "outside" if cx <= line_x else "inside"

    def _is_duplicate_crossing(self, records: List[Dict[str, Any]], tr: TrackedPerson, now_epoch: float) -> bool:
        records[:] = [r for r in records if (now_epoch - float(r["epoch"])) <= self.crossing_cooldown_sec]
        for r in records:
            dist = math.hypot(tr.centroid[0] - r["cx"], tr.centroid[1] - r["cy"])
            if dist <= 55.0:
                if tr.embedding is None or r.get("emb") is None:
                    return True
                if cosine_similarity(tr.embedding, r["emb"]) >= 0.72:
                    return True
        return False

    def update(
        self,
        frame_bgr: np.ndarray,
        *,
        now_epoch: float,
        timestamp_str: str = "",
        is_panning: bool = False,
        shelf_zones_px: Optional[List[Tuple[str, int, int, int, int]]] = None,
        bag_hsv_low: Tuple[int, int, int] = (0, 0, 195),
        bag_hsv_high: Tuple[int, int, int] = (179, 58, 255),
        door_line_x_norm: Optional[float] = None,
    ) -> Dict[str, Any]:
        if door_line_x_norm is not None:
            self.door_line_x_norm = float(door_line_x_norm)

        h, w = frame_bgr.shape[:2]
        if is_panning:
            # Kamera dönerken MOG2 modelini bozmadan pas geç
            return {
                "active_tracks": [],
                "new_entries": [],
                "new_exits": [],
                "new_passerbys": [],
                "pre_exit_shelf_probes": [],
                "suspicious_tracks": [],
                "staff_seen": [],
                "newly_identified_staff": [],
                "broom_detected": False,
                "bags_count": 0,
            }

        cur_luma = float(np.mean(cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)))
        illumination_shift = False
        if self._prev_mean_luma is not None and abs(cur_luma - self._prev_mean_luma) >= 22.0:
            self._flicker_cooldown = 2
            illumination_shift = True
        self._prev_mean_luma = cur_luma

        if self._flicker_cooldown > 0:
            self._flicker_cooldown -= 1
            self.bg_subtractor.apply(frame_bgr, learningRate=0.05)
            return {
                "active_tracks": list(self.tracks.values()),
                "new_entries": [],
                "new_exits": [],
                "new_passerbys": [],
                "pre_exit_shelf_probes": [],
                "suspicious_tracks": [],
                "staff_seen": [],
                "newly_identified_staff": [],
                "broom_detected": any(tr.holding_broom for tr in self.tracks.values()),
                "cleaning_tool_type": next((tr.cleaning_tool_type for tr in self.tracks.values() if tr.holding_broom), None),
                "cleaning_confidence": max((tr.cleaning_confidence for tr in self.tracks.values() if tr.holding_broom), default=0.0),
                "bags_count": 0,
                "illumination_shift": True,
            }

        fg_mask = self.bg_subtractor.apply(frame_bgr)
        # Gölgeleri temizle (MOG2 gölgeyi 127 olarak işaretler)
        _, fg_mask = cv2.threshold(fg_mask, 200, 255, cv2.THRESH_BINARY)
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_OPEN, kernel)
        fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, kernel)

        # Ani küresel gürültü (%58+ ön plan) durumunda kontur patlamasını bastır
        if float(np.mean(fg_mask > 0)) > 0.58:
            return {
                "active_tracks": list(self.tracks.values()),
                "new_entries": [],
                "new_exits": [],
                "new_passerbys": [],
                "pre_exit_shelf_probes": [],
                "suspicious_tracks": [],
                "staff_seen": [],
                "newly_identified_staff": [],
                "broom_detected": any(tr.holding_broom for tr in self.tracks.values()),
                "cleaning_tool_type": next((tr.cleaning_tool_type for tr in self.tracks.values() if tr.holding_broom), None),
                "cleaning_confidence": max((tr.cleaning_confidence for tr in self.tracks.values() if tr.holding_broom), default=0.0),
                "bags_count": 0,
                "illumination_shift": True,
            }

        contours, _ = cv2.findContours(fg_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        detections: List[Tuple[int, int, int, int]] = []
        for cnt in contours:
            area = cv2.contourArea(cnt)
            if area < self.min_person_area:
                continue
            x, y, bw, bh = cv2.boundingRect(cnt)
            # Çok yassı zemin yansıması/gürültüleri ele
            if bh < 24 or bw < 14 or (bw > bh * 2.6 and bh < 45):
                continue
            detections.append((x, y, bw, bh))

        # Poşet tespiti
        bags = detect_bags_in_frame(frame_bgr, hsv_low=bag_hsv_low, hsv_high=bag_hsv_high)

        # Mevcut track'leri hız tahmini + görünüm benzerliği ile eşleştir
        det_embeddings: Dict[int, Optional[np.ndarray]] = {}
        for di, (dx_b, dy_b, dbw, dbh) in enumerate(detections):
            dcrop = frame_bgr[max(0, dy_b):min(h, dy_b + dbh), max(0, dx_b):min(w, dx_b + dbw)]
            det_embeddings[di] = extract_person_embedding(dcrop)

        unmatched_tracks = set(self.tracks.keys())
        unmatched_dets = set(range(len(detections)))
        pairs: List[Tuple[float, int, int]] = []
        for tid in unmatched_tracks:
            tr = self.tracks[tid]
            pred_x = tr.centroid[0] + tr.velocity[0] * 0.65
            pred_y = tr.centroid[1] + tr.velocity[1] * 0.65
            for di in unmatched_dets:
                dcx, dcy = _box_center(detections[di])
                dist = math.hypot(pred_x - dcx, pred_y - dcy)
                if dist <= self.match_distance_px * 1.15:
                    app_bonus = 0.0
                    if tr.embedding is not None and det_embeddings[di] is not None:
                        app_bonus = 22.0 * cosine_similarity(tr.embedding, det_embeddings[di])
                    pairs.append((dist - app_bonus, tid, di))
        pairs.sort(key=lambda p: p[0])

        matched_tids = set()
        matched_dis = set()
        for _, tid, di in pairs:
            if tid in matched_tids or di in matched_dis:
                continue
            matched_tids.add(tid)
            matched_dis.add(di)
            self._update_track(self.tracks[tid], detections[di], frame_bgr, fg_mask, bags, shelf_zones_px, now_epoch, timestamp_str)

        # Eşleşmeyen algılamalar için yeni track aç
        for di in unmatched_dets:
            if di in matched_dis:
                continue
            box = detections[di]
            cx, cy = _box_center(box)
            tid = self._next_id
            self._next_id += 1
            tr = TrackedPerson(
                track_id=tid,
                box=box,
                centroid=(cx, cy),
                prev_centroid=(cx, cy),
                first_seen_epoch=now_epoch,
                last_seen_epoch=now_epoch,
                last_side=self._side_of_door(cx, w),
            )
            self._update_track(tr, box, frame_bgr, fg_mask, bags, shelf_zones_px, now_epoch, timestamp_str)
            self.tracks[tid] = tr

        # Eşleşmeyen track'lerin missed sayacını artır ve eskiyenleri sil
        new_entries: List[TrackedPerson] = []
        new_exits: List[TrackedPerson] = []
        new_passerbys: List[TrackedPerson] = []
        pre_exit_shelf_probes: List[TrackedPerson] = []
        suspicious_tracks: List[TrackedPerson] = []
        staff_seen: List[TrackedPerson] = []
        newly_identified_staff: List[TrackedPerson] = []
        new_bag_handovers: List[TrackedPerson] = []

        for tid in list(self.tracks.keys()):
            tr = self.tracks[tid]
            if tid not in matched_tids and tr.last_seen_epoch < now_epoch:
                tr.missed_frames += 1
                if tr.missed_frames > self.max_missed_frames:
                    # Dükkana hiç girmeden kapı önünden geçip gittiyse 'gelen geçen' olarak say
                    if not tr.is_staff and not tr.holding_broom and not tr.ever_inside and tr.outside_frames >= 2:
                        new_passerbys.append(tr)
                    del self.tracks[tid]
                    continue

            # Eğer daha önce müşteri girişi sayılmış bir iz sonradan çalışan veya süpürge tutan olarak tanındıysa geri al!
            if (tr.is_staff or tr.holding_broom) and tr.counted_entry and not tr.reclassified_as_staff:
                tr.reclassified_as_staff = True
                newly_identified_staff.append(tr)

            if (
                tr.bag_handover_detected
                and tr.bag_handover_epoch == now_epoch
                and not tr.is_staff
                and not tr.holding_broom
            ):
                new_bag_handovers.append(tr)

            cur_side = self._side_of_door(tr.centroid[0], w, prev_side=tr.last_side)
            if cur_side == "inside":
                tr.ever_inside = True
                tr.inside_frames += 1
            else:
                tr.outside_frames += 1

            prev_side = tr.last_side
            realistic_box = (tr.box[2] >= 16 and tr.box[3] >= 36)
            if prev_side is not None and cur_side != prev_side and realistic_box:
                if prev_side == "outside" and cur_side == "inside":
                    if tr.is_staff or tr.holding_broom:
                        staff_seen.append(tr)
                    elif not tr.counted_entry and tr.inside_frames >= 2:
                        if not self._is_duplicate_crossing(self._recent_entry_records, tr, now_epoch):
                            tr.counted_entry = True
                            self._recent_entry_records.append({
                                "epoch": now_epoch, "cx": tr.centroid[0], "cy": tr.centroid[1], "emb": tr.embedding
                            })
                            new_entries.append(tr)
                elif prev_side == "inside" and cur_side == "outside":
                    if tr.is_staff or tr.holding_broom:
                        staff_seen.append(tr)
                    elif not tr.counted_exit and tr.outside_frames >= 2:
                        if not self._is_duplicate_crossing(self._recent_exit_records, tr, now_epoch):
                            tr.counted_exit = True
                            self._recent_exit_records.append({
                                "epoch": now_epoch, "cx": tr.centroid[0], "cy": tr.centroid[1], "emb": tr.embedding
                            })
                            new_exits.append(tr)
            tr.last_side = cur_side

            # Dükkandan çıkmadan önce usulsüz hareket analizi:
            # Sadece yürüyüp geçen veya rafa dokunmayan kişide ASLA uyarı/bip üretme!
            if not tr.is_staff and not tr.holding_broom and cur_side == "inside":
                if tr.touched_shelf and tr.shelf_reach_frames >= 10 and not tr.currently_reaching_shelf and not tr.pre_exit_beep_sent and not tr.has_receipt:
                    tr.pre_exit_beep_sent = True
                    pre_exit_shelf_probes.append(tr)

                if tr.suspicion_score >= 0.72 and not tr.suspicion_alert_sent and not tr.has_receipt:
                    tr.suspicion_alert_sent = True
                    suspicious_tracks.append(tr)

        broom_tracks = [tr for tr in self.tracks.values() if tr.holding_broom]
        broom_active = bool(broom_tracks)
        best_clean_track = max(broom_tracks, key=lambda t: t.cleaning_confidence, default=None)
        active_inside = [tr for tr in self.tracks.values() if tr.last_side == "inside"]
        active_staff_in = sum(1 for tr in active_inside if tr.is_staff or tr.holding_broom)
        active_cust_in = max(0, len(active_inside) - active_staff_in)
        crowd_level = "Yoğun" if active_cust_in >= 4 else ("Normal" if active_cust_in >= 1 else "Sakin")
        return {
            "active_tracks": list(self.tracks.values()),
            "new_entries": new_entries,
            "new_exits": new_exits,
            "new_passerbys": new_passerbys,
            "pre_exit_shelf_probes": pre_exit_shelf_probes,
            "suspicious_tracks": suspicious_tracks,
            "staff_seen": staff_seen,
            "newly_identified_staff": newly_identified_staff,
            "new_bag_handovers": new_bag_handovers,
            "broom_detected": broom_active,
            "cleaning_tool_type": best_clean_track.cleaning_tool_type if best_clean_track else None,
            "cleaning_confidence": best_clean_track.cleaning_confidence if best_clean_track else 0.0,
            "active_customers_count": active_cust_in,
            "active_staff_count": active_staff_in,
            "crowd_level": crowd_level,
            "illumination_shift": illumination_shift,
            "bags_count": len(bags),
        }

    def _update_track(
        self,
        tr: TrackedPerson,
        box: Tuple[int, int, int, int],
        frame_bgr: np.ndarray,
        fg_mask: Optional[np.ndarray],
        bags: List[Tuple[int, int, int, int]],
        shelf_zones_px: Optional[List[Tuple[str, int, int, int, int]]],
        now_epoch: float,
        timestamp_str: str,
    ) -> None:
        tr.prev_centroid = tr.centroid
        tr.box = box
        tr.centroid = _box_center(box)
        tr.velocity = (
            0.6 * tr.velocity[0] + 0.4 * (tr.centroid[0] - tr.prev_centroid[0]),
            0.6 * tr.velocity[1] + 0.4 * (tr.centroid[1] - tr.prev_centroid[1]),
        )
        tr.dwell_seconds = max(0.0, now_epoch - tr.first_seen_epoch)
        tr.last_seen_epoch = now_epoch
        tr.missed_frames = 0

        x, y, bw, bh = box
        # Alt ve orta bölge hareket salınımı izleme (süpürge / paspas / masa silme için)
        if fg_mask is not None and fg_mask.shape[:2] == frame_bgr.shape[:2]:
            ly1 = min(frame_bgr.shape[0] - 1, y + int(bh * 0.65))
            ly2 = min(frame_bgr.shape[0], y + bh + 6)
            lx1 = max(0, x - int(bw * 0.35))
            lx2 = min(frame_bgr.shape[1], x + bw + int(bw * 0.35))
            low_fg = fg_mask[ly1:ly2, lx1:lx2]
            if low_fg.size > 0:
                cols = np.nonzero(low_fg > 0)[1]
                if cols.size >= 8:
                    tr.lower_motion_xs.append(float(lx1 + np.mean(cols)))
                    tr.lower_motion_xs = tr.lower_motion_xs[-12:]
            my1 = min(frame_bgr.shape[0] - 1, y + int(bh * 0.28))
            my2 = min(frame_bgr.shape[0], y + int(bh * 0.68))
            mid_fg = fg_mask[my1:my2, lx1:lx2]
            if mid_fg.size > 0:
                mcols = np.nonzero(mid_fg > 0)[1]
                if mcols.size >= 8:
                    tr.mid_motion_xs.append(float(lx1 + np.mean(mcols)))
                    tr.mid_motion_xs = tr.mid_motion_xs[-12:]

        crop = frame_bgr[max(0, y):min(frame_bgr.shape[0], y + bh), max(0, x):min(frame_bgr.shape[1], x + bw)]
        emb = extract_person_embedding(crop)
        if emb is not None:
            tr.embedding = emb if tr.embedding is None else (0.7 * tr.embedding + 0.3 * emb)
            norm = float(np.linalg.norm(tr.embedding))
            if norm > 1e-6:
                tr.embedding = tr.embedding / norm
            match, score = self.staff_bank.match(tr.embedding, timestamp=timestamp_str)
            if match is not None:
                tr.is_staff = True
                tr.staff_id = match["id"]
                tr.staff_name = match["name"]
                tr.staff_score = score

        # Canlı takipte yalnızca fiziksel süpürge/paspas sap+başlık algılaması kullan (el/ayak salınımı yanlış alarm vermesin!)
        clean_probe = analyze_cleaning_tool_near_person(
            frame_bgr, fg_mask, box,
            lower_motion_xs=None,
            mid_motion_xs=None,
            stationary_person=False,
        )
        if clean_probe["detected"] and clean_probe["tool_type"] == "broom":
            tr.broom_frames = min(12, tr.broom_frames + 1)
            tr.cleaning_tool_type = clean_probe["tool_type"]
            tr.cleaning_confidence = max(tr.cleaning_confidence, float(clean_probe["confidence"]))
        else:
            tr.broom_frames = max(0, tr.broom_frames - 2)
        tr.holding_broom = tr.broom_frames >= 6
        if tr.holding_broom:
            tr.suspicion_score = 0.0
            tr.suspicion_reasons.clear()
        elif tr.broom_frames == 0:
            tr.cleaning_tool_type = None
            tr.cleaning_confidence = 0.0

        # Poşet taşıma kontrolü — Dışarıdan elinde poşetle gelen müşteriyi ayırt et!
        had_bag = tr.carrying_bag
        if any(_boxes_overlap_or_near(box, b) for b in bags):
            tr.bag_frames += 1
            if tr.bag_frames >= 2:
                tr.carrying_bag = True
                # Dışarıdayken veya içeri girdikten ilk 4 saniye içinde zaten poşet varsa -> dışarıdan getirilmiş poşet!
                if tr.last_side == "outside" or (now_epoch - tr.first_seen_epoch) <= 4.0 or not tr.ever_inside:
                    tr.entered_with_bag = True
                elif not tr.is_staff and not tr.holding_broom and tr.ever_inside and not tr.bag_handover_detected:
                    tr.bag_handover_detected = True
                    tr.bag_handover_epoch = now_epoch
                    tr.bag_handover_at = timestamp_str
                if not had_bag and not tr.entered_with_bag and tr.touched_shelf and tr.shelf_reach_frames >= 6 and not tr.has_receipt:
                    tr.suspicion_score = min(1.0, tr.suspicion_score + 0.55)
                    if "Raf teması sonrası poşet/gizleme hareketi" not in tr.suspicion_reasons:
                        tr.suspicion_reasons.append("Raf teması sonrası poşet/gizleme hareketi")

        # Raf etkileşim (el uzatma / ürün inceleme) ve usulsüz hareket kontrolü
        in_shelf_now = False
        if shelf_zones_px:
            for zid, sx1, sy1, sx2, sy2 in shelf_zones_px:
                # Kişi kutusu veya el uzantısı (10px tolerans) raf bölgesiyle kesişiyor mu?
                if not (x + bw < sx1 - 10 or x > sx2 + 10 or y + bh < sy1 - 6 or y > sy2 + 6):
                    in_shelf_now = True
                    tr.shelf_reach_frames += 1
                    if not tr.currently_reaching_shelf:
                        tr.currently_reaching_shelf = True
                        tr.shelf_reach_count += 1
                    tr.touched_shelf = True
                    if zid not in tr.shelf_ids:
                        tr.shelf_ids.append(zid)
        if not in_shelf_now:
            tr.currently_reaching_shelf = False

        # Tekrarlanan raf yoklaması veya uzun süre rafta oyalanıp ödeme yapmama şüphesi
        if not tr.is_staff and not tr.has_receipt:
            if tr.shelf_reach_count >= 2:
                tr.suspicion_score = max(tr.suspicion_score, 0.70)
                if "Birden fazla kez rafa el uzatma (satış yok)" not in tr.suspicion_reasons:
                    tr.suspicion_reasons.append("Birden fazla kez rafa el uzatma (satış yok)")
            if tr.shelf_reach_frames >= 12 and (now_epoch - tr.first_seen_epoch) >= 20.0:
                tr.suspicion_score = max(tr.suspicion_score, 0.68)
                if "Raf önünde uzun süreli şüpheli temas" not in tr.suspicion_reasons:
                    tr.suspicion_reasons.append("Raf önünde uzun süreli şüpheli temas")

    def mark_active_customers_paid(self) -> int:
        """Fiş kesildiğinde içerideki (staff olmayan) aktif müşterileri ödendi olarak işaretler."""
        marked = 0
        for tr in self.tracks.values():
            if not tr.is_staff and not tr.has_receipt:
                tr.has_receipt = True
                marked += 1
        return marked

    def get_track(self, track_id: int) -> Optional[TrackedPerson]:
        return self.tracks.get(track_id)
