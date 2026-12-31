"""Açık kaynak bilgisayarlı görü (CV) iyileştirme katmanı.

- filterpy: 4-durumlu Kalman filtresiyle (x, y, vx, vy) kişi merkezlerini yumuşatır; kapı ve kasa
  bölgelerindeki anlık zıplama/titremeyi azaltır.
- supervision: Poligon/kasa bölgesi analiz köprüsü (kurulu değilse güvenli Python fallback).
- BagHandoverDetector: Çalışandan müşteriye poşet teslim edildiği TAM ANI tespit eder (girişte
  elinde poşet olmayan müşterinin içeride yeni poşet edindiği an, çalışan/kasa yakınlığı desteğiyle).
- probe_installed_cv_libraries: GPU ortamındaki aktif CV kütüphanelerini ve sürümlerini raporlar.
"""

from __future__ import annotations

import importlib
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np


def _pkg_version(module_name: str) -> Optional[str]:
    try:
        mod = importlib.import_module(module_name)
        return str(getattr(mod, "__version__", "installed"))
    except Exception:
        return None


def probe_installed_cv_libraries() -> Dict[str, Any]:
    """Kurulu açık kaynak bilgisayarlı görü kütüphanelerini güvenli şekilde yoklar."""
    targets = {
        "ultralytics": "ultralytics",
        "supervision": "supervision",
        "filterpy": "filterpy",
        "scikit_learn": "sklearn",
        "mediapipe": "mediapipe",
        "onnxruntime": "onnxruntime",
        "lap": "lap",
        "scipy": "scipy",
    }
    versions: Dict[str, Optional[str]] = {label: _pkg_version(mod) for label, mod in targets.items()}
    return {
        "available": [k for k, v in versions.items() if v is not None],
        "versions": versions,
        "kalman_ready": versions["filterpy"] is not None,
        "supervision_ready": versions["supervision"] is not None,
        "mediapipe_ready": versions["mediapipe"] is not None,
        "sklearn_ready": versions["scikit_learn"] is not None,
    }


class _SingleTrackKalman:
    """filterpy.kalman.KalmanFilter (sabit hız modeli) veya EMA yedek yumuşatıcı."""

    def __init__(self, x: float, y: float) -> None:
        self._kf = None
        self._x = float(x)
        self._y = float(y)
        try:
            from filterpy.kalman import KalmanFilter  # type: ignore

            kf = KalmanFilter(dim_x=4, dim_z=2)
            kf.F = np.array(
                [[1, 0, 1, 0], [0, 1, 0, 1], [0, 0, 1, 0], [0, 0, 0, 1]],
                dtype=np.float32,
            )
            kf.H = np.array([[1, 0, 0, 0], [0, 1, 0, 0]], dtype=np.float32)
            kf.R *= 6.0
            kf.P *= 20.0
            kf.Q *= 0.25
            kf.x = np.array([[x], [y], [0.0], [0.0]], dtype=np.float32)
            self._kf = kf
        except Exception:
            self._kf = None

    def update(self, x: float, y: float) -> Tuple[float, float]:
        if self._kf is not None:
            self._kf.predict()
            self._kf.update(np.array([[float(x)], [float(y)]], dtype=np.float32))
            self._x = float(self._kf.x[0, 0])
            self._y = float(self._kf.x[1, 0])
            return self._x, self._y
        self._x = 0.65 * self._x + 0.35 * float(x)
        self._y = 0.65 * self._y + 0.35 * float(y)
        return self._x, self._y


class KalmanCentroidSmoother:
    """Track kimliği bazında Kalman merkez yumuşatıcı."""

    def __init__(self, max_tracks: int = 256) -> None:
        self.max_tracks = int(max_tracks)
        self._filters: Dict[int, _SingleTrackKalman] = {}

    def smooth(self, track_id: int, x: float, y: float) -> Tuple[float, float]:
        tid = int(track_id)
        flt = self._filters.get(tid)
        if flt is None:
            if len(self._filters) >= self.max_tracks:
                oldest = next(iter(self._filters))
                self._filters.pop(oldest, None)
            flt = _SingleTrackKalman(x, y)
            self._filters[tid] = flt
            return float(x), float(y)
        return flt.update(x, y)

    def drop(self, track_id: int) -> None:
        self._filters.pop(int(track_id), None)

    def reset(self) -> None:
        self._filters.clear()


class SupervisionAnalyticsBridge:
    """supervision.PolygonZone köprüsü (kasa / poşet teslim bölgesi analizi)."""

    def __init__(self, polygon_norm: Optional[Sequence[Tuple[float, float]]] = None) -> None:
        self.polygon_norm: List[Tuple[float, float]] = list(
            polygon_norm or [(0.20, 0.25), (0.80, 0.25), (0.80, 0.90), (0.20, 0.90)]
        )
        self._sv = None
        try:
            import supervision as sv  # type: ignore

            self._sv = sv
        except Exception:
            self._sv = None

    @property
    def using_supervision(self) -> bool:
        return self._sv is not None

    def point_in_zone(self, x_norm: float, y_norm: float) -> bool:
        xs = [p[0] for p in self.polygon_norm]
        ys = [p[1] for p in self.polygon_norm]
        return min(xs) <= float(x_norm) <= max(xs) and min(ys) <= float(y_norm) <= max(ys)

    def filter_bboxes_in_zone(
        self,
        bboxes: Sequence[Tuple[int, int, int, int]],
        frame_shape: Tuple[int, int],
    ) -> List[bool]:
        if not bboxes:
            return []
        fh, fw = max(1, int(frame_shape[0])), max(1, int(frame_shape[1]))
        if self._sv is not None:
            try:
                sv = self._sv
                poly_px = np.array(
                    [[int(px * fw), int(py * fh)] for px, py in self.polygon_norm],
                    dtype=np.int32,
                )
                zone = sv.PolygonZone(polygon=poly_px)
                dets = sv.Detections(xyxy=np.array(bboxes, dtype=np.float32))
                triggered = zone.trigger(detections=dets)
                return [bool(v) for v in triggered]
            except Exception:
                pass
        out: List[bool] = []
        for x1, y1, x2, y2 in bboxes:
            cx = ((x1 + x2) * 0.5) / fw
            cy = ((y1 + y2) * 0.5) / fh
            out.append(self.point_in_zone(cx, cy))
        return out


def _bbox_center(b: Tuple[int, int, int, int]) -> Tuple[float, float]:
    return ((b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5)


class BagHandoverDetector:
    """Çalışandan müşteriye poşet teslim edildiği anı tespit eder.

    Girişte elinde poşet olmayan bir müşteri içerideyken (veya çalışan/kasa yakınına gelip)
    yeni bir mağaza poşeti taşıdığı ilk doğrulanmış anda `bag_handover` kaydı üretir.
    """

    def __init__(
        self,
        *,
        staff_proximity_ratio: float = 1.6,
        counter_zone: Optional[SupervisionAnalyticsBridge] = None,
    ) -> None:
        self.staff_proximity_ratio = float(staff_proximity_ratio)
        self.counter_zone = counter_zone or SupervisionAnalyticsBridge()
        self._entry_had_bag: Dict[int, bool] = {}
        self._emitted_tracks: set[int] = set()
        self.handovers: Dict[int, Dict[str, Any]] = {}

    def record_entry_bag_state(self, track_id: int, had_bag: bool) -> None:
        self._entry_had_bag.setdefault(int(track_id), bool(had_bag))

    def clear_track(self, track_id: int) -> None:
        tid = int(track_id)
        self._entry_had_bag.pop(tid, None)
        self._emitted_tracks.discard(tid)
        self.handovers.pop(tid, None)

    def evaluate(
        self,
        *,
        track_id: int,
        bbox: Tuple[int, int, int, int],
        bags: Sequence[Dict[str, Any]],
        staff_bboxes: Sequence[Tuple[int, int, int, int]] = (),
        frame_shape: Tuple[int, int] = (720, 1280),
        now_epoch: float = 0.0,
        customer_label: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        tid = int(track_id)
        if tid in self._emitted_tracks:
            return None
        if self._entry_had_bag.get(tid, False):
            return None
        if not bags:
            return None

        cx, cy = _bbox_center(bbox)
        pw = max(24.0, float(bbox[2] - bbox[0]))
        near_staff = False
        for sb in staff_bboxes:
            sx, sy = _bbox_center(sb)
            sw = max(24.0, float(sb[2] - sb[0]))
            if math.hypot(cx - sx, cy - sy) <= max(pw, sw) * self.staff_proximity_ratio:
                near_staff = True
                break

        in_counter = bool(self.counter_zone.filter_bboxes_in_zone([bbox], frame_shape)[0])
        bag_confs = [float(b.get("confidence") or 0.65) for b in bags]
        base_conf = max(bag_confs) if bag_confs else 0.65
        boosted_conf = min(0.99, base_conf + (0.14 if near_staff else 0.0) + (0.06 if in_counter else 0.0))

        reason = (
            "Çalışan yakınında yeni poşet teslimi"
            if near_staff
            else ("Kasa/tezgah bölgesinde yeni poşet teslimi" if in_counter else "İçeride yeni poşet edinimi")
        )
        record = {
            "track_id": tid,
            "handover_epoch": float(now_epoch),
            "confidence": round(boosted_conf, 3),
            "bag_count": len(bags),
            "near_staff": near_staff,
            "in_counter_zone": in_counter,
            "customer_label": customer_label or f"Müşteri #{tid}",
            "reason": reason,
        }
        self._emitted_tracks.add(tid)
        self.handovers[tid] = record
        return record
