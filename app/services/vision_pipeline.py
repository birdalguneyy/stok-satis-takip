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
                    if not isinstance(item, dict) or not item.get("embedding"):
                        continue
                    loaded.append({
                        "id": str(item.get("id") or f"staff_{uuid.uuid4().hex[:8]}"),
                        "name": str(item.get("name") or "Çalışan")[:60],
                        "role": str(item.get("role") or "personel")[:40],
                        "embedding": [float(x) for x in item["embedding"]],
                        "samples": int(item.get("samples") or 1),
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
    ) -> Optional[Dict[str, Any]]:
        vec = embedding if embedding is not None else extract_person_embedding(crop_bgr)
        if vec is None:
            return None
        vec = vec.astype(np.float32)
        norm = float(np.linalg.norm(vec))
        if norm < 1e-6:
            return None
        vec = vec / norm

        clean_name = str(name or "Çalışan").strip()[:60] or "Çalışan"
        # Aynı isim veya ID varsa güncelle (EMA ile birleştir)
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
                p["samples"] = n + 1
                p["last_seen_at"] = timestamp or p.get("last_seen_at", "")
                self._save()
                return {
                    "id": p["id"],
                    "name": p["name"],
                    "role": p["role"],
                    "samples": p["samples"],
                    "updated": True,
                }

        new_prof = {
            "id": staff_id or f"staff_{uuid.uuid4().hex[:8]}",
            "name": clean_name,
            "role": str(role or "personel")[:40],
            "embedding": [round(float(x), 6) for x in vec],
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
            "updated": False,
        }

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
        """Verilen görünüm vektörünü kayıtlı çalışanlarla karşılaştırır."""
        if embedding is None or not self._profiles:
            return None, 0.0

        best_prof: Optional[Dict[str, Any]] = None
        best_score = 0.0
        for p in self._profiles:
            pv = np.array(p["embedding"], dtype=np.float32)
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
    carrying_bag: bool = False
    bag_frames: int = 0
    touched_shelf: bool = False
    shelf_ids: List[str] = field(default_factory=list)
    counted_entry: bool = False
    counted_exit: bool = False
    has_receipt: bool = False
    last_side: Optional[str] = None  # "outside" | "inside"
    embedding: Optional[np.ndarray] = None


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

    def _side_of_door(self, cx: float, frame_w: int) -> str:
        line_x = self.door_line_x_norm * frame_w
        if self.outside_side == "right":
            return "outside" if cx >= line_x else "inside"
        return "outside" if cx <= line_x else "inside"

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
                "staff_seen": [],
                "bags_count": 0,
            }

        fg_mask = self.bg_subtractor.apply(frame_bgr)
        # Gölgeleri temizle (MOG2 gölgeyi 127 olarak işaretler)
        _, fg_mask = cv2.threshold(fg_mask, 200, 255, cv2.THRESH_BINARY)
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_OPEN, kernel)
        fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, kernel)

        contours, _ = cv2.findContours(fg_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        detections: List[Tuple[int, int, int, int]] = []
        for cnt in contours:
            area = cv2.contourArea(cnt)
            if area < self.min_person_area:
                continue
            x, y, bw, bh = cv2.boundingRect(cnt)
            # Çok yassı gürültüleri ele
            if bh < 24 or bw < 14:
                continue
            detections.append((x, y, bw, bh))

        # Poşet tespiti
        bags = detect_bags_in_frame(frame_bgr, hsv_low=bag_hsv_low, hsv_high=bag_hsv_high)

        # Mevcut track'leri en yakın algılamayla eşleştir (greedy minimum mesafe)
        unmatched_tracks = set(self.tracks.keys())
        unmatched_dets = set(range(len(detections)))
        pairs: List[Tuple[float, int, int]] = []
        for tid in unmatched_tracks:
            tr = self.tracks[tid]
            for di in unmatched_dets:
                dcx, dcy = _box_center(detections[di])
                dist = math.hypot(tr.centroid[0] - dcx, tr.centroid[1] - dcy)
                if dist <= self.match_distance_px:
                    pairs.append((dist, tid, di))
        pairs.sort(key=lambda p: p[0])

        matched_tids = set()
        matched_dis = set()
        for _, tid, di in pairs:
            if tid in matched_tids or di in matched_dis:
                continue
            matched_tids.add(tid)
            matched_dis.add(di)
            self._update_track(self.tracks[tid], detections[di], frame_bgr, bags, shelf_zones_px, now_epoch, timestamp_str)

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
            self._update_track(tr, box, frame_bgr, bags, shelf_zones_px, now_epoch, timestamp_str)
            self.tracks[tid] = tr

        # Eşleşmeyen track'lerin missed sayacını artır ve eskiyenleri sil
        new_entries: List[TrackedPerson] = []
        new_exits: List[TrackedPerson] = []
        staff_seen: List[TrackedPerson] = []

        for tid in list(self.tracks.keys()):
            tr = self.tracks[tid]
            if tid not in matched_tids and tr.last_seen_epoch < now_epoch:
                tr.missed_frames += 1
                if tr.missed_frames > self.max_missed_frames:
                    del self.tracks[tid]
                    continue

            cur_side = self._side_of_door(tr.centroid[0], w)
            prev_side = tr.last_side
            if prev_side is not None and cur_side != prev_side:
                if prev_side == "outside" and cur_side == "inside":
                    if tr.is_staff:
                        staff_seen.append(tr)
                    elif not tr.counted_entry:
                        tr.counted_entry = True
                        new_entries.append(tr)
                elif prev_side == "inside" and cur_side == "outside":
                    if tr.is_staff:
                        staff_seen.append(tr)
                    elif not tr.counted_exit:
                        tr.counted_exit = True
                        new_exits.append(tr)
            tr.last_side = cur_side

        return {
            "active_tracks": list(self.tracks.values()),
            "new_entries": new_entries,
            "new_exits": new_exits,
            "staff_seen": staff_seen,
            "bags_count": len(bags),
        }

    def _update_track(
        self,
        tr: TrackedPerson,
        box: Tuple[int, int, int, int],
        frame_bgr: np.ndarray,
        bags: List[Tuple[int, int, int, int]],
        shelf_zones_px: Optional[List[Tuple[str, int, int, int, int]]],
        now_epoch: float,
        timestamp_str: str,
    ) -> None:
        tr.prev_centroid = tr.centroid
        tr.box = box
        tr.centroid = _box_center(box)
        tr.last_seen_epoch = now_epoch
        tr.missed_frames = 0

        x, y, bw, bh = box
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

        # Poşet taşıma kontrolü
        if any(_boxes_overlap_or_near(box, b) for b in bags):
            tr.bag_frames += 1
            if tr.bag_frames >= 2:
                tr.carrying_bag = True

        # Raf etkileşim kontrolü
        if shelf_zones_px:
            cx, cy = tr.centroid
            for zid, sx1, sy1, sx2, sy2 in shelf_zones_px:
                if sx1 <= cx <= sx2 and sy1 <= cy <= sy2:
                    tr.touched_shelf = True
                    if zid not in tr.shelf_ids:
                        tr.shelf_ids.append(zid)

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
