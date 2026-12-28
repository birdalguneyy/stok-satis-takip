"""Aşama 4: Raftan ürün alma / geri koyma analizi (YOLO11n-Pose el/bilek takibi + raf ROI)."""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from app.vision.gpu_runtime import probe_gpu_runtime
from app.vision.people_tracker import DEFAULT_MODELS_DIR, DEFAULT_YOLO_CONFIG_DIR


@dataclass
class HandObservation:
    """Bir kişinin tespit edilen sol/sağ bilek (el) konumu."""

    track_id: int
    hand_side: str  # "left" | "right"
    wrist_norm: Tuple[float, float]
    confidence: float


@dataclass
class ShelfInteractionEvent:
    """Raf ROI üzerinde doğrulanan ürün alma / geri koyma / değişim olayı."""

    event_id: str
    camera_id: str
    shelf_id: str
    shelf_name: str
    track_id: int
    action: str  # "taken" | "put_back" | "shelf_changed"
    confidence: float
    diff_score: float
    edge_delta: float
    occurred_ts: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "camera_id": self.camera_id,
            "shelf_id": self.shelf_id,
            "shelf_name": self.shelf_name,
            "track_id": self.track_id,
            "action": self.action,
            "confidence": round(self.confidence, 3),
            "diff_score": round(self.diff_score, 2),
            "edge_delta": round(self.edge_delta, 4),
            "occurred_ts": round(self.occurred_ts, 3),
        }


def _bbox_iou(a: Sequence[float], b: Sequence[float]) -> float:
    ax1, ay1, ax2, ay2 = float(a[0]), float(a[1]), float(a[2]), float(a[3])
    bx1, by1, bx2, by2 = float(b[0]), float(b[1]), float(b[2]), float(b[3])
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    return inter / max(1e-6, area_a + area_b - inter)


class ShelfInteractionAnalyzer:
    """El/bilek teması öncesi ve sonrası raf ROI karşılaştırmasıyla taken / put_back ayırt eder."""

    def __init__(
        self,
        shelf_zones: Optional[Sequence[Dict[str, Any]]] = None,
        *,
        camera_id: str = "cam_main",
        diff_threshold: float = 12.0,
        edge_delta_threshold: float = 0.012,
        settle_frames: int = 2,
        min_hand_conf: float = 0.30,
        touch_pad_norm: float = 0.02,
    ) -> None:
        self.camera_id = str(camera_id or "cam_main")
        self.diff_threshold = float(diff_threshold)
        self.edge_delta_threshold = float(edge_delta_threshold)
        self.settle_frames = max(1, int(settle_frames))
        self.min_hand_conf = float(min_hand_conf)
        self.touch_pad_norm = float(touch_pad_norm)
        self._shelf_zones: List[Dict[str, Any]] = []
        self._states: Dict[str, Dict[str, Any]] = {}
        self.net_taken_by_track: Dict[int, int] = {}
        self.set_shelf_zones(shelf_zones or [])

    def set_shelf_zones(self, zones: Sequence[Dict[str, Any]]) -> None:
        cleaned: List[Dict[str, Any]] = []
        for idx, z in enumerate(zones):
            if not isinstance(z, dict):
                continue
            zid = str(z.get("id") or f"raf_{idx + 1}")
            cleaned.append(
                {
                    "id": zid,
                    "name": str(z.get("name") or f"Raf {idx + 1}"),
                    "x": max(0.0, min(0.95, float(z.get("x", 0.05)))),
                    "y": max(0.0, min(0.95, float(z.get("y", 0.12)))),
                    "w": max(0.05, min(1.0, float(z.get("w", 0.45)))),
                    "h": max(0.05, min(1.0, float(z.get("h", 0.55)))),
                }
            )
        self._shelf_zones = cleaned
        valid_ids = {z["id"] for z in cleaned}
        self._states = {k: v for k, v in self._states.items() if k in valid_ids}

    def reset(self) -> None:
        self._states.clear()
        self.net_taken_by_track.clear()

    def _roi_features(self, frame_bgr: np.ndarray, zone: Dict[str, Any]) -> Tuple[np.ndarray, float]:
        h, w = frame_bgr.shape[:2]
        x1 = max(0, min(w - 2, int(zone["x"] * w)))
        y1 = max(0, min(h - 2, int(zone["y"] * h)))
        x2 = max(x1 + 2, min(w, int((zone["x"] + zone["w"]) * w)))
        y2 = max(y1 + 2, min(h, int((zone["y"] + zone["h"]) * h)))
        roi_gray = cv2.GaussianBlur(cv2.cvtColor(frame_bgr[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY), (5, 5), 0)
        edges = cv2.Canny(roi_gray, 45, 130)
        edge_density = float(np.mean(edges > 0))
        return roi_gray, edge_density

    def _hand_in_zone(self, hand: HandObservation, zone: Dict[str, Any]) -> bool:
        if hand.confidence < self.min_hand_conf:
            return False
        hx, hy = hand.wrist_norm
        p = self.touch_pad_norm
        return (
            zone["x"] - p <= hx <= zone["x"] + zone["w"] + p
            and zone["y"] - p <= hy <= zone["y"] + zone["h"] + p
        )

    def update(
        self,
        frame_bgr: np.ndarray,
        hands: Sequence[HandObservation],
        now_ts: float,
    ) -> Dict[str, Any]:
        events: List[Dict[str, Any]] = []
        active_touches: List[Dict[str, Any]] = []

        for zone in self._shelf_zones:
            zid = zone["id"]
            roi_gray, edge_density = self._roi_features(frame_bgr, zone)
            st = self._states.get(zid)
            if st is None or st["clean_gray"].shape != roi_gray.shape:
                self._states[zid] = {
                    "clean_gray": roi_gray.copy(),
                    "clean_edge_density": edge_density,
                    "touch_active": False,
                    "pre_gray": None,
                    "pre_edge_density": 0.0,
                    "touch_track_id": -1,
                    "quiet_frames": 0,
                }
                continue

            touching = [h for h in hands if self._hand_in_zone(h, zone)]
            if touching:
                best_hand = max(touching, key=lambda item: item.confidence)
                if not st["touch_active"]:
                    st["touch_active"] = True
                    st["pre_gray"] = st["clean_gray"].copy()
                    st["pre_edge_density"] = float(st["clean_edge_density"])
                    st["touch_track_id"] = int(best_hand.track_id)
                st["quiet_frames"] = 0
                active_touches.append(
                    {
                        "shelf_id": zid,
                        "shelf_name": zone["name"],
                        "track_id": st["touch_track_id"],
                    }
                )
                continue

            if st["touch_active"]:
                st["quiet_frames"] += 1
                if st["quiet_frames"] >= self.settle_frames:
                    pre_gray = st["pre_gray"]
                    pre_edge = float(st["pre_edge_density"])
                    # Aydınlanma normalize mutlak fark (global ışık değişimini bastırır)
                    pre_f = pre_gray.astype(np.float32) - float(np.mean(pre_gray))
                    cur_f = roi_gray.astype(np.float32) - float(np.mean(roi_gray))
                    abs_diff = np.abs(cur_f - pre_f)
                    diff_score = float(np.mean(abs_diff))
                    changed_ratio = float(np.mean(abs_diff > 18.0))
                    edge_delta = float(edge_density - pre_edge)
                    tid = int(st["touch_track_id"])

                    st["touch_active"] = False
                    st["pre_gray"] = None
                    st["quiet_frames"] = 0
                    st["clean_gray"] = roi_gray.copy()
                    st["clean_edge_density"] = edge_density

                    if diff_score >= self.diff_threshold or changed_ratio >= 0.04:
                        effective_score = max(diff_score, changed_ratio * 100.0)
                        if edge_delta <= -self.edge_delta_threshold:
                            action = "taken"
                            conf = min(0.95, 0.55 + min(0.30, effective_score / 80.0) + min(0.10, abs(edge_delta) * 2.5))
                            self.net_taken_by_track[tid] = self.net_taken_by_track.get(tid, 0) + 1
                        elif edge_delta >= self.edge_delta_threshold:
                            action = "put_back"
                            conf = min(0.95, 0.55 + min(0.30, effective_score / 80.0) + min(0.10, abs(edge_delta) * 2.5))
                            self.net_taken_by_track[tid] = max(0, self.net_taken_by_track.get(tid, 0) - 1)
                        else:
                            action = "shelf_changed"
                            conf = min(0.65, 0.40 + min(0.25, effective_score / 100.0))

                        ev = ShelfInteractionEvent(
                            event_id=f"sh_{uuid.uuid4().hex[:10]}",
                            camera_id=self.camera_id,
                            shelf_id=zid,
                            shelf_name=zone["name"],
                            track_id=tid,
                            action=action,
                            confidence=conf,
                            diff_score=diff_score,
                            edge_delta=edge_delta,
                            occurred_ts=now_ts,
                        )
                        events.append(ev.to_dict())
            else:
                # Sakin durumda temiz referansı yavaş EMA ile güncelle
                st["clean_gray"] = cv2.addWeighted(st["clean_gray"], 0.92, roi_gray, 0.08, 0)
                st["clean_edge_density"] = 0.92 * float(st["clean_edge_density"]) + 0.08 * edge_density

        return {
            "events": events,
            "active_touches": active_touches,
            "net_taken_by_track": dict(self.net_taken_by_track),
        }


class YoloPoseHandDetector:
    """GTX 1070 (CUDA 12.6, FP32) üzerinde YOLO11n-Pose ile sol/sağ bilek tespiti."""

    LEFT_WRIST = 9
    RIGHT_WRIST = 10

    def __init__(
        self,
        *,
        model_name: str = "yolo11n-pose.pt",
        models_dir: Path | str = DEFAULT_MODELS_DIR,
        conf: float = 0.35,
        imgsz: int = 640,
        device: Optional[str] = None,
    ) -> None:
        self.models_dir = Path(models_dir)
        self.models_dir.mkdir(parents=True, exist_ok=True)
        DEFAULT_YOLO_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("YOLO_CONFIG_DIR", str(DEFAULT_YOLO_CONFIG_DIR))

        self.model_path = self.models_dir / model_name
        self.conf = float(conf)
        self.imgsz = int(imgsz)

        gpu = probe_gpu_runtime(run_kernel_check=False)
        self.device = device or gpu["device"]
        self.use_fp16 = bool(gpu["use_fp16"]) if str(self.device).startswith("cuda") else False
        self.gpu_info = gpu

        from ultralytics import YOLO  # type: ignore

        self.model = YOLO(str(self.model_path))

    def detect_hands(
        self,
        frame_bgr: np.ndarray,
        *,
        tracked_people: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Tuple[List[HandObservation], float]:
        h = max(1, int(frame_bgr.shape[0]))
        w = max(1, int(frame_bgr.shape[1]))
        t0 = time.perf_counter()
        results = self.model.predict(
            frame_bgr,
            conf=self.conf,
            imgsz=self.imgsz,
            device=self.device,
            half=self.use_fp16,
            verbose=False,
        )
        inference_ms = (time.perf_counter() - t0) * 1000.0
        hands: List[HandObservation] = []

        if not results or results[0].keypoints is None or len(results[0].keypoints) == 0:
            return hands, inference_ms

        kpts_xy = results[0].keypoints.xy.detach().cpu().numpy()
        kpts_conf = (
            results[0].keypoints.conf.detach().cpu().numpy()
            if results[0].keypoints.conf is not None
            else None
        )
        boxes_xyxy = (
            results[0].boxes.xyxy.detach().cpu().numpy()
            if results[0].boxes is not None and len(results[0].boxes) == len(kpts_xy)
            else None
        )

        for idx, person_kpts in enumerate(kpts_xy):
            tid = idx + 1
            if tracked_people and boxes_xyxy is not None:
                best_iou = 0.0
                for tp in tracked_people:
                    if "bbox" not in tp or "track_id" not in tp:
                        continue
                    iou = _bbox_iou(boxes_xyxy[idx], tp["bbox"])
                    if iou > best_iou:
                        best_iou = iou
                        tid = int(tp["track_id"])
                if best_iou < 0.15:
                    tid = idx + 1

            for kp_idx, side in ((self.LEFT_WRIST, "left"), (self.RIGHT_WRIST, "right")):
                if kp_idx >= len(person_kpts):
                    continue
                kx, ky = float(person_kpts[kp_idx][0]), float(person_kpts[kp_idx][1])
                kconf = float(kpts_conf[idx][kp_idx]) if kpts_conf is not None else 0.7
                if kx <= 0.0 and ky <= 0.0:
                    continue
                hands.append(
                    HandObservation(
                        track_id=tid,
                        hand_side=side,
                        wrist_norm=(max(0.0, min(1.0, kx / w)), max(0.0, min(1.0, ky / h))),
                        confidence=kconf,
                    )
                )

        return hands, inference_ms


class ShelfInteractionEngine:
    """YOLO11n-Pose el/bilek tespiti + raf ROI alma/geri koyma motoru."""

    def __init__(
        self,
        shelf_zones: Optional[Sequence[Dict[str, Any]]] = None,
        *,
        camera_id: str = "cam_main",
        model_name: str = "yolo11n-pose.pt",
        models_dir: Path | str = DEFAULT_MODELS_DIR,
        imgsz: int = 640,
        conf: float = 0.35,
    ) -> None:
        self.hand_detector = YoloPoseHandDetector(
            model_name=model_name,
            models_dir=models_dir,
            conf=conf,
            imgsz=imgsz,
        )
        self.analyzer = ShelfInteractionAnalyzer(shelf_zones=shelf_zones, camera_id=camera_id)
        self._ema_ms: Optional[float] = None

    def process_frame(
        self,
        frame_bgr: np.ndarray,
        *,
        tracked_people: Optional[Sequence[Dict[str, Any]]] = None,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = float(now_ts if now_ts is not None else time.time())
        hands, inf_ms = self.hand_detector.detect_hands(frame_bgr, tracked_people=tracked_people)
        t_an = time.perf_counter()
        result = self.analyzer.update(frame_bgr, hands, ts)
        total_ms = inf_ms + (time.perf_counter() - t_an) * 1000.0
        self._ema_ms = total_ms if self._ema_ms is None else (0.85 * self._ema_ms + 0.15 * total_ms)
        return {
            **result,
            "hands_detected": len(hands),
            "inference_ms": round(total_ms, 2),
            "inference_fps": round(1000.0 / max(1e-3, self._ema_ms), 2),
            "device": self.hand_detector.device,
            "use_fp16": self.hand_detector.use_fp16,
        }
