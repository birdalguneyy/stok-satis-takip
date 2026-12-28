"""Aşama 3: Otomatik kalibrasyon (kapı, raf, kasa, giriş çizgisi), tek tık onay ve kamera kayma izleyici."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from app.config import TURKEY_TZ
from app.vision.config import CameraSpec, VisionConfigStore
from app.vision.people_tracker import EntryLine


def _now_iso() -> str:
    return datetime.now(TURKEY_TZ).isoformat(timespec="seconds")


def _clamp_rect(rect: Dict[str, Any], *, default_name: str = "Bölge", default_id: str = "zone") -> Dict[str, Any]:
    x = max(0.0, min(0.95, float(rect.get("x", 0.0))))
    y = max(0.0, min(0.95, float(rect.get("y", 0.0))))
    w = max(0.05, min(1.0 - x, float(rect.get("w", 0.20))))
    h = max(0.05, min(1.0 - y, float(rect.get("h", 0.20))))
    return {
        "id": str(rect.get("id") or default_id)[:48],
        "name": str(rect.get("name") or default_name)[:80],
        "x": round(x, 4),
        "y": round(y, 4),
        "w": round(w, 4),
        "h": round(h, 4),
    }


def _clamp_entry_line(raw: Dict[str, Any]) -> Dict[str, Any]:
    p1_raw = raw.get("p1") or [0.66, 0.08]
    p2_raw = raw.get("p2") or [0.66, 0.92]
    p1 = [round(max(0.0, min(1.0, float(p1_raw[0]))), 4), round(max(0.0, min(1.0, float(p1_raw[1]))), 4)]
    p2 = [round(max(0.0, min(1.0, float(p2_raw[0]))), 4), round(max(0.0, min(1.0, float(p2_raw[1]))), 4)]
    inside_side = "right" if str(raw.get("inside_side") or "left").lower() == "right" else "left"
    deadband = max(0.005, min(0.10, float(raw.get("deadband_norm", 0.015))))
    return {
        "p1": p1,
        "p2": p2,
        "inside_side": inside_side,
        "deadband_norm": round(deadband, 4),
    }


@dataclass
class CalibrationProposal:
    """Önerilen veya kasiyer tarafından onaylanan kamera bölge/çizgi kalibrasyonu."""

    camera_id: str
    status: str  # "proposed" | "approved" | "recalibration_required"
    door_zone: Dict[str, Any]
    entry_line: Dict[str, Any]
    shelf_zones: List[Dict[str, Any]] = field(default_factory=list)
    cashier_zone: Dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    proposed_at: str = field(default_factory=_now_iso)
    approved_at: Optional[str] = None
    approved_by: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "status": self.status,
            "door_zone": dict(self.door_zone),
            "entry_line": dict(self.entry_line),
            "shelf_zones": [dict(z) for z in self.shelf_zones],
            "cashier_zone": dict(self.cashier_zone),
            "confidence": round(float(self.confidence), 3),
            "proposed_at": self.proposed_at,
            "approved_at": self.approved_at,
            "approved_by": self.approved_by,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CalibrationProposal":
        return cls(
            camera_id=str(data.get("camera_id") or "cam_main"),
            status=str(data.get("status") or "proposed"),
            door_zone=_clamp_rect(data.get("door_zone") or {}, default_name="Kapı Bölgesi", default_id="kapi"),
            entry_line=_clamp_entry_line(data.get("entry_line") or {}),
            shelf_zones=[
                _clamp_rect(z, default_name=f"Raf {i + 1}", default_id=f"raf_{i + 1}")
                for i, z in enumerate(data.get("shelf_zones") or [])
                if isinstance(z, dict)
            ],
            cashier_zone=_clamp_rect(data.get("cashier_zone") or {}, default_name="Kasa Bölgesi", default_id="kasa"),
            confidence=float(data.get("confidence", 0.0)),
            proposed_at=str(data.get("proposed_at") or _now_iso()),
            approved_at=data.get("approved_at"),
            approved_by=data.get("approved_by"),
        )

    def to_entry_line(self) -> EntryLine:
        el = self.entry_line
        return EntryLine(
            p1=(float(el["p1"][0]), float(el["p1"][1])),
            p2=(float(el["p2"][0]), float(el["p2"][1])),
            inside_side=str(el.get("inside_side") or "left"),
            deadband_norm=float(el.get("deadband_norm", 0.015)),
        )


class AutoCalibrator:
    """Kameradan kapı, raf, kasa ve giriş çizgisi önerir; tek tık onay veya kasiyer düzeltmesiyle kaydeder."""

    def propose_from_frame(
        self,
        frame_bgr: np.ndarray,
        *,
        camera_id: str = "cam_main",
        track_points: Optional[Sequence[Tuple[float, float]]] = None,
    ) -> CalibrationProposal:
        small = cv2.resize(frame_bgr, (320, 180))
        h, w = small.shape[:2]
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        blur = cv2.GaussianBlur(gray, (5, 5), 0)
        edges = cv2.Canny(blur, 45, 135)
        sobel_x = np.abs(cv2.Sobel(blur, cv2.CV_32F, 1, 0, ksize=3))
        sobel_y = np.abs(cv2.Sobel(blur, cv2.CV_32F, 0, 1, ksize=3))

        # 1) Kapı ve giriş çizgisi önerisi (dikey kenar + parlaklık + varsa geçiş yoğunluğu)
        n_cols = 16
        col_w = max(1, w // n_cols)
        best_col = 11
        best_score = -1.0
        track_xs = [float(p[0]) for p in (track_points or []) if 0.0 <= float(p[0]) <= 1.0]

        for ci in range(1, n_cols - 1):
            x1, x2 = ci * col_w, min(w, (ci + 2) * col_w)
            vert = float(np.mean(sobel_x[int(h * 0.08) : int(h * 0.88), x1:x2]))
            lum = float(np.mean(blur[int(h * 0.08) : int(h * 0.78), x1:x2])) / 255.0
            cx_norm = (x1 + x2) / (2.0 * w)
            traj_bonus = 0.0
            if track_xs:
                near = sum(1 for sx in track_xs if abs(sx - cx_norm) <= 0.14)
                traj_bonus = (near / len(track_xs)) * 35.0
            edge_prior = 6.0 if (cx_norm >= 0.58 or cx_norm <= 0.38) else 0.0
            score = vert * 0.45 + lum * 14.0 + traj_bonus + edge_prior
            if score > best_score:
                best_score = score
                best_col = ci

        door_cx = max(0.10, min(0.90, (best_col + 1) / float(n_cols)))
        inside_side = "left" if door_cx >= 0.5 else "right"
        door_zone = _clamp_rect(
            {
                "id": "kapi",
                "name": "Önerilen Kapı Bölgesi",
                "x": max(0.0, min(0.78, door_cx - 0.11)),
                "y": 0.08,
                "w": 0.22,
                "h": 0.84,
            }
        )
        entry_line = _clamp_entry_line(
            {
                "p1": [round(door_cx, 4), 0.08],
                "p2": [round(door_cx, 4), 0.92],
                "inside_side": inside_side,
                "deadband_norm": 0.015,
            }
        )

        # 2) Raf bölgeleri (kapı dışında yüksek doku/kenar yoğunluklu en fazla 3 alan)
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

        door_c1 = int(door_zone["x"] * gx)
        door_c2 = int((door_zone["x"] + door_zone["w"]) * gx)
        shelf_mask = np.zeros((gy, gx), dtype=np.uint8)
        for r in range(0, 6):
            for c in range(gx):
                if door_c1 <= c <= door_c2:
                    continue
                if edge_grid[r, c] >= 0.09:
                    shelf_mask[r, c] = 255

        cnts, _ = cv2.findContours(shelf_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        shelves: List[Dict[str, Any]] = []
        for idx, cnt in enumerate(sorted(cnts, key=cv2.contourArea, reverse=True)[:3]):
            cx_g, cy_g, cw_g, ch_g = cv2.boundingRect(cnt)
            if cw_g * ch_g < 2:
                continue
            shelves.append(
                _clamp_rect(
                    {
                        "id": f"raf_{idx + 1}",
                        "name": f"Önerilen Raf {idx + 1}",
                        "x": cx_g / float(gx),
                        "y": cy_g / float(gy),
                        "w": max(0.14, cw_g / float(gx)),
                        "h": max(0.18, ch_g / float(gy)),
                    }
                )
            )
        if not shelves:
            default_sx = 0.05 if inside_side == "left" else 0.38
            shelves.append(
                _clamp_rect(
                    {"id": "raf_1", "name": "Önerilen Ana Raf", "x": default_sx, "y": 0.12, "w": 0.48, "h": 0.56}
                )
            )

        # 3) Kasa / tezgah bölgesi (orta kuşakta yatay kenar baskın alan)
        best_tc = int(np.argmax(np.mean(horiz_grid[3:6, :], axis=0)))
        cashier_x = max(0.04, min(0.74, (best_tc - 1) / float(gx)))
        cashier_zone = _clamp_rect(
            {
                "id": "kasa",
                "name": "Önerilen Kasa / Tezgah",
                "x": cashier_x,
                "y": 0.40,
                "w": 0.24,
                "h": 0.26,
            }
        )

        # Güven skoru: belirgin kapı + raf tespiti + varsa geçiş verisi
        conf = 0.55
        if best_score > 14.0:
            conf += 0.18
        if len(shelves) >= 1 and float(np.max(edge_grid)) >= 0.12:
            conf += 0.15
        if track_xs:
            conf += 0.10
        conf = round(min(0.98, conf), 3)

        return CalibrationProposal(
            camera_id=camera_id,
            status="proposed",
            door_zone=door_zone,
            entry_line=entry_line,
            shelf_zones=shelves,
            cashier_zone=cashier_zone,
            confidence=conf,
            proposed_at=_now_iso(),
        )

    def approve(
        self,
        proposal: CalibrationProposal,
        *,
        config_store: Optional[VisionConfigStore] = None,
        approved_by: str = "Kasiyer",
        overrides: Optional[Dict[str, Any]] = None,
    ) -> CalibrationProposal:
        """Öneriyi tek tıkla (overrides=None) veya kasiyer düzeltmeleriyle onaylar ve kaydeder."""
        ov = overrides or {}
        door_zone = _clamp_rect(ov.get("door_zone") or proposal.door_zone, default_name="Kapı Bölgesi", default_id="kapi")
        entry_line = _clamp_entry_line(ov.get("entry_line") or proposal.entry_line)
        raw_shelves = ov.get("shelf_zones") if isinstance(ov.get("shelf_zones"), list) else proposal.shelf_zones
        shelf_zones = [
            _clamp_rect(z, default_name=f"Raf {i + 1}", default_id=f"raf_{i + 1}")
            for i, z in enumerate(raw_shelves)
            if isinstance(z, dict)
        ]
        cashier_zone = _clamp_rect(
            ov.get("cashier_zone") or proposal.cashier_zone,
            default_name="Kasa Bölgesi",
            default_id="kasa",
        )

        approved = CalibrationProposal(
            camera_id=proposal.camera_id,
            status="approved",
            door_zone=door_zone,
            entry_line=entry_line,
            shelf_zones=shelf_zones,
            cashier_zone=cashier_zone,
            confidence=proposal.confidence,
            proposed_at=proposal.proposed_at,
            approved_at=_now_iso(),
            approved_by=str(approved_by or "Kasiyer")[:60],
        )

        if config_store is not None:
            existing = config_store.get_camera(approved.camera_id)
            if existing is None:
                existing = CameraSpec(camera_id=approved.camera_id, name=approved.camera_id)
            existing.zones = {
                "door_zone": approved.door_zone,
                "shelf_zones": approved.shelf_zones,
                "cashier_zone": approved.cashier_zone,
                "calibration_status": approved.status,
                "approved_at": approved.approved_at,
                "approved_by": approved.approved_by,
                "confidence": approved.confidence,
            }
            existing.entry_line = approved.entry_line
            config_store.upsert_camera(existing)

        return approved


class CameraShiftMonitor:
    """ORB + RANSAC homografi ve faz korelasyonu ile kalıcı kamera kaymasını algılar."""

    def __init__(
        self,
        *,
        shift_threshold_px: float = 12.0,
        min_inlier_ratio: float = 0.28,
        sustained_frames: int = 3,
        nfeatures: int = 400,
    ) -> None:
        self.shift_threshold_px = float(shift_threshold_px)
        self.min_inlier_ratio = float(min_inlier_ratio)
        self.sustained_frames = max(1, int(sustained_frames))
        self.orb = cv2.ORB_create(nfeatures=int(nfeatures))
        self.matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)

        self._ref_gray: Optional[np.ndarray] = None
        self._ref_kp: Any = None
        self._ref_des: Any = None
        self._shift_streak = 0
        self._total_checks = 0

    def _prep_gray(self, frame_bgr: np.ndarray) -> np.ndarray:
        small = cv2.resize(frame_bgr, (320, 180))
        return cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

    def set_reference(self, frame_bgr: np.ndarray) -> None:
        gray = self._prep_gray(frame_bgr)
        self._ref_gray = gray
        self._ref_kp, self._ref_des = self.orb.detectAndCompute(gray, None)
        self._shift_streak = 0

    def check_frame(
        self,
        frame_bgr: np.ndarray,
        *,
        calibrator: Optional[AutoCalibrator] = None,
        camera_id: str = "cam_main",
    ) -> Dict[str, Any]:
        gray = self._prep_gray(frame_bgr)
        if self._ref_gray is None:
            self.set_reference(frame_bgr)
            return {
                "shifted": False,
                "shift_px": 0.0,
                "inlier_ratio": 1.0,
                "streak": 0,
                "message": "Referans kare kaydedildi.",
                "suggested_proposal": None,
            }

        self._total_checks += 1
        h, w = gray.shape[:2]

        # 1) Faz korelasyonu (hızlı global kayma ölçümü)
        phase_shift = 0.0
        phase_resp = 0.0
        try:
            (pdx, pdy), phase_resp = cv2.phaseCorrelate(np.float32(self._ref_gray), np.float32(gray))
            phase_shift = math.hypot(float(pdx), float(pdy))
        except Exception:
            pass

        # 2) ORB + RANSAC homografi (dönme / açı değişimi / perspektif kayması)
        hom_shift = 0.0
        inlier_ratio = 1.0
        has_orb = self._ref_des is not None and len(self._ref_des) >= 12
        if has_orb:
            kp2, des2 = self.orb.detectAndCompute(gray, None)
            if des2 is None or len(des2) < 12:
                inlier_ratio = 0.0
            else:
                matches = self.matcher.match(self._ref_des, des2)
                matches = sorted(matches, key=lambda m: m.distance)[:100]
                if len(matches) < 10:
                    inlier_ratio = 0.0
                else:
                    src_pts = np.float32([self._ref_kp[m.queryIdx].pt for m in matches]).reshape(-1, 1, 2)
                    dst_pts = np.float32([kp2[m.trainIdx].pt for m in matches]).reshape(-1, 1, 2)
                    H, mask = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, 5.0)
                    if H is not None and mask is not None:
                        inlier_ratio = float(mask.sum()) / max(1, len(matches))
                        center = np.array([[[w / 2.0, h / 2.0]]], dtype=np.float32)
                        proj = cv2.perspectiveTransform(center, H)
                        hom_shift = math.hypot(float(proj[0, 0, 0] - w / 2.0), float(proj[0, 0, 1] - h / 2.0))
                    else:
                        inlier_ratio = 0.0

        shift_px = round(max(hom_shift, phase_shift if phase_resp >= 0.25 else 0.0), 2)
        inlier_rounded = round(inlier_ratio, 3)

        frame_shifted = (shift_px >= self.shift_threshold_px) or (has_orb and inlier_ratio < self.min_inlier_ratio)
        if frame_shifted:
            self._shift_streak += 1
        else:
            self._shift_streak = 0

        confirmed = self._shift_streak >= self.sustained_frames
        suggested = None
        if confirmed and calibrator is not None:
            prop = calibrator.propose_from_frame(frame_bgr, camera_id=camera_id)
            prop.status = "recalibration_required"
            suggested = prop.to_dict()

        return {
            "shifted": confirmed,
            "shift_px": shift_px,
            "inlier_ratio": inlier_rounded,
            "streak": self._shift_streak,
            "message": (
                f"Kamera açısı değişti (kayma: {shift_px:.1f} px). Yeniden kalibrasyon öneriliyor."
                if confirmed
                else "Kamera konumu sabit."
            ),
            "suggested_proposal": suggested,
        }
