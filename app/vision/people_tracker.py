"""Aşama 2: YOLO11 + ByteTrack ile gerçek zamanlı müşteri sayma, takip ve bekleme süresi modülü."""

from __future__ import annotations

import math
import os
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

import numpy as np

from app.vision.gpu_runtime import probe_gpu_runtime

DEFAULT_MODELS_DIR = Path(r"E:\GallusVision\models")
DEFAULT_YOLO_CONFIG_DIR = Path(r"E:\GallusVision\config")


@dataclass
class EntryLine:
    """Normalleştirilmiş (0..1) kapı giriş çizgisi ve deadband jitter koruması."""

    p1: Tuple[float, float] = (0.66, 0.08)
    p2: Tuple[float, float] = (0.66, 0.92)
    inside_side: str = "left"  # "left" | "right" (çizgi vektörüne göre p1 -> p2)
    deadband_norm: float = 0.015

    def signed_distance(self, x_norm: float, y_norm: float) -> float:
        x1, y1 = self.p1
        x2, y2 = self.p2
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        if length < 1e-6:
            return x_norm - x1
        # Pozitif: p1->p2 dikey aşağı bakarken çizginin solu (+x için x < x1)
        cross = dx * (y_norm - y1) - dy * (x_norm - x1)
        return cross / length

    def classify_point(self, x_norm: float, y_norm: float) -> Optional[str]:
        """Noktayı 'inside', 'outside' veya deadband içindeyse None olarak sınıflandırır."""
        dist = self.signed_distance(x_norm, y_norm)
        if abs(dist) <= self.deadband_norm:
            return None
        # p1=(0.66,0.08) -> p2=(0.66,0.92): dx=0, dy=+0.84.
        # x < 0.66 -> cross = -dy*(x-0.66) > 0 (ekranın solu).
        is_left = dist > 0.0
        inside_is_left = self.inside_side.lower() != "right"
        return "inside" if (is_left == inside_is_left) else "outside"


@dataclass
class PersonTrackState:
    track_id: int
    bbox: Tuple[int, int, int, int]
    foot_norm: Tuple[float, float]
    confidence: float
    first_seen_ts: float
    last_seen_ts: float
    current_side: Optional[str] = None
    pending_side: Optional[str] = None
    side_streak: int = 0
    ever_inside: bool = False
    counted_entry: bool = False
    counted_exit: bool = False
    dwell_sec: float = 0.0
    trajectory: Deque[Tuple[float, float]] = field(default_factory=lambda: deque(maxlen=60))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "track_id": self.track_id,
            "bbox": list(self.bbox),
            "foot_norm": [round(self.foot_norm[0], 4), round(self.foot_norm[1], 4)],
            "confidence": round(self.confidence, 3),
            "current_side": self.current_side,
            "ever_inside": self.ever_inside,
            "counted_entry": self.counted_entry,
            "counted_exit": self.counted_exit,
            "dwell_sec": round(self.dwell_sec, 2),
        }


class LineCrossingCounter:
    """Deadband ve taraf onay sayacı ile çift sayımı önleyen giriş/çıkış/geçen sayacı."""

    def __init__(
        self,
        entry_line: Optional[EntryLine] = None,
        *,
        min_side_frames: int = 2,
        max_track_age_sec: float = 3.0,
    ) -> None:
        self.entry_line = entry_line or EntryLine()
        self.min_side_frames = max(1, int(min_side_frames))
        self.max_track_age_sec = max(0.2, float(max_track_age_sec))
        self.tracks: Dict[int, PersonTrackState] = {}
        self.entries = 0
        self.exits = 0
        self.passerbys = 0

    def reset(self) -> None:
        self.tracks.clear()
        self.entries = 0
        self.exits = 0
        self.passerbys = 0

    def update(
        self,
        detections: Sequence[Tuple[int, Tuple[int, int, int, int], float]],
        frame_shape: Tuple[int, ...],
        now_ts: float,
        *,
        exclude_track_ids: Optional[set[int]] = None,
    ) -> Dict[str, Any]:
        h = max(1, int(frame_shape[0]))
        w = max(1, int(frame_shape[1]))
        excluded = {int(x) for x in exclude_track_ids} if exclude_track_ids else set()

        new_entries: List[int] = []
        new_exits: List[int] = []
        new_passerbys: List[int] = []
        seen_ids: set[int] = set()

        for track_id, bbox, conf in detections:
            tid = int(track_id)
            if tid in excluded:
                self.tracks.pop(tid, None)
                continue
            x1, y1, x2, y2 = (int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3]))
            fx = max(0.0, min(1.0, ((x1 + x2) / 2.0) / w))
            fy = max(0.0, min(1.0, y2 / float(h)))
            seen_ids.add(tid)

            raw_side = self.entry_line.classify_point(fx, fy)
            state = self.tracks.get(tid)
            if state is None:
                state = PersonTrackState(
                    track_id=tid,
                    bbox=(x1, y1, x2, y2),
                    foot_norm=(fx, fy),
                    confidence=float(conf),
                    first_seen_ts=now_ts,
                    last_seen_ts=now_ts,
                    current_side=raw_side,
                    ever_inside=(raw_side == "inside"),
                )
                state.trajectory.append((fx, fy))
                self.tracks[tid] = state
                continue

            state.bbox = (x1, y1, x2, y2)
            state.foot_norm = (fx, fy)
            state.confidence = float(conf)
            state.last_seen_ts = now_ts
            state.dwell_sec = max(0.0, now_ts - state.first_seen_ts)
            state.trajectory.append((fx, fy))

            if raw_side is None:
                continue

            if state.current_side is None:
                state.current_side = raw_side
                if raw_side == "inside":
                    state.ever_inside = True
                state.pending_side = None
                state.side_streak = 0
                continue

            if raw_side == state.current_side:
                state.pending_side = None
                state.side_streak = 0
                if raw_side == "inside":
                    state.ever_inside = True
                continue

            if state.pending_side == raw_side:
                state.side_streak += 1
            else:
                state.pending_side = raw_side
                state.side_streak = 1

            if state.side_streak >= self.min_side_frames:
                prev_side = state.current_side
                state.current_side = raw_side
                state.pending_side = None
                state.side_streak = 0

                if prev_side == "outside" and raw_side == "inside":
                    state.ever_inside = True
                    if not state.counted_entry:
                        state.counted_entry = True
                        self.entries += 1
                        new_entries.append(tid)
                elif prev_side == "inside" and raw_side == "outside":
                    if not state.counted_exit:
                        state.counted_exit = True
                        self.exits += 1
                        new_exits.append(tid)

        # Süresi dolan izleri temizle ve hiç içeri girmeyenleri 'passerby' olarak say
        for tid in list(self.tracks.keys()):
            if tid in seen_ids:
                continue
            tr = self.tracks[tid]
            if (now_ts - tr.last_seen_ts) > self.max_track_age_sec:
                if not tr.ever_inside:
                    self.passerbys += 1
                    new_passerbys.append(tid)
                del self.tracks[tid]

        current_inside = sum(1 for tr in self.tracks.values() if tr.current_side == "inside")
        return {
            "entries": self.entries,
            "exits": self.exits,
            "current_inside": current_inside,
            "passerbys": self.passerbys,
            "active_tracks": [tr.to_dict() for tr in self.tracks.values()],
            "new_entries": new_entries,
            "new_exits": new_exits,
            "new_passerbys": new_passerbys,
        }

    def get_stats(self) -> Dict[str, Any]:
        return {
            "entries": self.entries,
            "exits": self.exits,
            "current_inside": sum(1 for tr in self.tracks.values() if tr.current_side == "inside"),
            "passerbys": self.passerbys,
            "active_track_count": len(self.tracks),
        }


class YoloByteTrackPeopleCounter:
    """GTX 1070 (CUDA 12.6, FP32) uyumlu YOLO11 + ByteTrack müşteri sayma & takip motoru."""

    def __init__(
        self,
        *,
        model_name: str = "yolo11n.pt",
        models_dir: Path | str = DEFAULT_MODELS_DIR,
        entry_line: Optional[EntryLine] = None,
        conf: float = 0.35,
        iou: float = 0.50,
        imgsz: int = 640,
        device: Optional[str] = None,
    ) -> None:
        self.models_dir = Path(models_dir)
        self.models_dir.mkdir(parents=True, exist_ok=True)
        DEFAULT_YOLO_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("YOLO_CONFIG_DIR", str(DEFAULT_YOLO_CONFIG_DIR))

        self.model_path = self.models_dir / model_name
        self.conf = float(conf)
        self.iou = float(iou)
        self.imgsz = int(imgsz)

        gpu = probe_gpu_runtime(run_kernel_check=False)
        self.device = device or gpu["device"]
        self.use_fp16 = bool(gpu["use_fp16"]) if str(self.device).startswith("cuda") else False
        self.gpu_info = gpu

        from ultralytics import YOLO  # type: ignore

        self.model = YOLO(str(self.model_path))
        self.counter = LineCrossingCounter(entry_line=entry_line)
        self._ema_ms: Optional[float] = None
        self._frames_processed = 0

    def reset(self) -> None:
        self.counter.reset()
        self._ema_ms = None
        self._frames_processed = 0

    def process_frame(
        self,
        frame_bgr: np.ndarray,
        *,
        now_ts: Optional[float] = None,
        exclude_track_ids: Optional[set[int]] = None,
    ) -> Dict[str, Any]:
        ts = float(now_ts if now_ts is not None else time.time())
        t0 = time.perf_counter()
        results = self.model.track(
            frame_bgr,
            persist=True,
            tracker="bytetrack.yaml",
            classes=[0],
            conf=self.conf,
            iou=self.iou,
            imgsz=self.imgsz,
            device=self.device,
            half=self.use_fp16,
            verbose=False,
        )
        inference_ms = (time.perf_counter() - t0) * 1000.0
        self._frames_processed += 1
        self._ema_ms = inference_ms if self._ema_ms is None else (0.85 * self._ema_ms + 0.15 * inference_ms)

        detections: List[Tuple[int, Tuple[int, int, int, int], float]] = []
        if results and results[0].boxes is not None and len(results[0].boxes) > 0:
            boxes = results[0].boxes
            xyxy = boxes.xyxy.detach().cpu().numpy()
            confs = boxes.conf.detach().cpu().numpy()
            ids = (
                boxes.id.detach().cpu().numpy().astype(int)
                if boxes.id is not None
                else np.arange(1, len(xyxy) + 1)
            )
            for tid, box, score in zip(ids, xyxy, confs):
                detections.append((int(tid), (int(box[0]), int(box[1]), int(box[2]), int(box[3])), float(score)))

        counts = self.counter.update(detections, frame_bgr.shape, ts, exclude_track_ids=exclude_track_ids)
        fps = round(1000.0 / max(1e-3, self._ema_ms), 2)
        return {
            **counts,
            "detections_count": len(detections),
            "inference_ms": round(inference_ms, 2),
            "inference_fps": fps,
            "device": self.device,
            "use_fp16": self.use_fp16,
        }

    def get_stats(self) -> Dict[str, Any]:
        return {
            **self.counter.get_stats(),
            "frames_processed": self._frames_processed,
            "avg_inference_ms": round(self._ema_ms, 2) if self._ema_ms is not None else None,
            "inference_fps": round(1000.0 / max(1e-3, self._ema_ms), 2) if self._ema_ms else 0.0,
            "device": self.device,
            "use_fp16": self.use_fp16,
            "model_path": str(self.model_path),
        }
