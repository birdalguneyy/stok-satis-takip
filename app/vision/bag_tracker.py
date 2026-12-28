"""Aşama 5: Poşet ayrımı — girişte elde olan poşetleri takip kimliğine kaydetme ve yalnızca yenilerini sayma."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from app.vision.gpu_runtime import probe_gpu_runtime
from app.vision.people_tracker import DEFAULT_MODELS_DIR, DEFAULT_YOLO_CONFIG_DIR

COCO_BAG_CLASSES = {24: "backpack", 26: "handbag", 28: "suitcase"}
OIV7_BAG_MODEL = "yolov8s-oiv7.pt"
BAG_CLASS_NAMES = {
    "plastic bag",
    "plastic_bag",
    "shopping bag",
    "handbag",
    "backpack",
    "suitcase",
    "briefcase",
    "luggage and bags",
}


@dataclass
class BagDetection:
    bbox: Tuple[int, int, int, int]  # (x1, y1, x2, y2)
    label: str  # "backpack" | "handbag" | "suitcase" | "plastic_bag"
    confidence: float
    embedding: Optional[np.ndarray] = None
    rel_area: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bbox": list(self.bbox),
            "label": self.label,
            "confidence": round(self.confidence, 3),
            "rel_area": round(self.rel_area, 4),
        }


def _iou(a: Sequence[float], b: Sequence[float]) -> float:
    ix1, iy1 = max(float(a[0]), float(b[0])), max(float(a[1]), float(b[1]))
    ix2, iy2 = min(float(a[2]), float(b[2])), min(float(a[3]), float(b[3]))
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    aa = max(0.0, float(a[2]) - float(a[0])) * max(0.0, float(a[3]) - float(a[1]))
    ab = max(0.0, float(b[2]) - float(b[0])) * max(0.0, float(b[3]) - float(b[1]))
    return inter / max(1e-6, aa + ab - inter)


def _near_person(person_bbox: Sequence[int], bag_bbox: Sequence[int], pad: int = 24) -> bool:
    px1, py1, px2, py2 = int(person_bbox[0]), int(person_bbox[1]), int(person_bbox[2]), int(person_bbox[3])
    bx1, by1, bx2, by2 = int(bag_bbox[0]), int(bag_bbox[1]), int(bag_bbox[2]), int(bag_bbox[3])
    return not (bx2 < px1 - pad or bx1 > px2 + pad or by2 < py1 - pad or by1 > py2 + pad)


def extract_bag_embedding(crop_bgr: np.ndarray) -> Optional[np.ndarray]:
    """Poşet/çanta kırpıntısından L2-normalize HSV renk histogramı çıkarır."""
    if crop_bgr is None or crop_bgr.size == 0 or crop_bgr.shape[0] < 8 or crop_bgr.shape[1] < 8:
        return None
    resized = cv2.resize(crop_bgr, (32, 32), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(resized, cv2.COLOR_BGR2HSV)
    parts: List[np.ndarray] = []
    for ch, bins, rng in ((0, 12, [0, 180]), (1, 8, [0, 256]), (2, 6, [0, 256])):
        hist = cv2.calcHist([hsv], [ch], None, [bins], rng).flatten().astype(np.float32)
        s = float(hist.sum())
        if s > 1e-6:
            hist /= s
        parts.append(hist)
    vec = np.concatenate(parts)
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 1e-6 else None


def bag_similarity(a: BagDetection, b: BagDetection) -> float:
    if a.embedding is None or b.embedding is None or a.embedding.shape != b.embedding.shape:
        return 0.0
    denom = float(np.linalg.norm(a.embedding) * np.linalg.norm(b.embedding))
    if denom < 1e-6:
        return 0.0
    sim = float(np.dot(a.embedding, b.embedding) / denom)
    # Benzer alan oranı bonusu/cezası
    if a.rel_area > 0.0 and b.rel_area > 0.0:
        ratio = min(a.rel_area, b.rel_area) / max(a.rel_area, b.rel_area)
        sim = 0.85 * sim + 0.15 * ratio
    return max(0.0, min(1.0, sim))


def detect_plastic_bags_near_person(
    frame_bgr: np.ndarray,
    person_bbox: Tuple[int, int, int, int],
    *,
    hsv_low: Tuple[int, int, int] = (0, 0, 195),
    hsv_high: Tuple[int, int, int] = (179, 60, 255),
) -> List[BagDetection]:
    """Kişinin el/bel/alt gövde çevresindeki açık renkli alışveriş/mama poşeti adaylarını bulur."""
    h, w = frame_bgr.shape[:2]
    px1, py1, px2, py2 = person_bbox
    pw, ph = max(1, px2 - px1), max(1, py2 - py1)
    rx1 = max(0, px1 - max(20, int(pw * 0.35)))
    ry1 = max(0, py1 + int(ph * 0.32))
    rx2 = min(w, px2 + max(20, int(pw * 0.35)))
    ry2 = min(h, py2 + max(10, int(ph * 0.08)))
    if rx2 - rx1 < 12 or ry2 - ry1 < 12:
        return []

    roi = frame_bgr[ry1:ry2, rx1:rx2]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array(hsv_low, dtype=np.uint8), np.array(hsv_high, dtype=np.uint8))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)

    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    out: List[BagDetection] = []
    frame_area = float(max(1, h * w))
    for cnt in cnts:
        area = cv2.contourArea(cnt)
        if area < 140 or area > 9000:
            continue
        bx, by, bw, bh = cv2.boundingRect(cnt)
        aspect = bw / max(1.0, float(bh))
        if not (0.30 <= aspect <= 2.40):
            continue
        gx1, gy1, gx2, gy2 = rx1 + bx, ry1 + by, rx1 + bx + bw, ry1 + by + bh
        emb = extract_bag_embedding(frame_bgr[gy1:gy2, gx1:gx2])
        out.append(
            BagDetection(
                bbox=(gx1, gy1, gx2, gy2),
                label="plastic_bag",
                confidence=0.62,
                embedding=emb,
                rel_area=float((bw * bh) / frame_area),
            )
        )
    return out


class BagOwnershipTracker:
    """Girişte elde olan poşetleri track_id'ye kaydeder; çıkışta yalnızca yeni olanları sayar."""

    def __init__(self, *, match_threshold: float = 0.78) -> None:
        self.match_threshold = float(match_threshold)
        self.entry_bags: Dict[int, List[BagDetection]] = {}

    def reset(self) -> None:
        self.entry_bags.clear()

    def clear_track(self, track_id: int) -> None:
        self.entry_bags.pop(int(track_id), None)

    def record_entry_bags(self, track_id: int, bags: Sequence[BagDetection]) -> None:
        tid = int(track_id)
        existing = self.entry_bags.get(tid, [])
        if not bags:
            self.entry_bags.setdefault(tid, existing)
            return
        merged = list(existing)
        for bag in bags:
            if not any(bag_similarity(bag, prev) >= self.match_threshold for prev in merged):
                merged.append(bag)
        self.entry_bags[tid] = merged

    def evaluate_exit(self, track_id: int, exit_bags: Sequence[BagDetection]) -> Dict[str, Any]:
        tid = int(track_id)
        known = list(self.entry_bags.get(tid, []))
        exiting = list(exit_bags)

        used_known: set[int] = set()
        used_exit: set[int] = set()
        pairs: List[Tuple[float, int, int]] = []
        for ei, eb in enumerate(exiting):
            for ki, kb in enumerate(known):
                sim = bag_similarity(eb, kb)
                if sim >= self.match_threshold:
                    pairs.append((sim, ei, ki))
        pairs.sort(key=lambda item: item[0], reverse=True)

        for sim, ei, ki in pairs:
            if ei in used_exit or ki in used_known:
                continue
            used_exit.add(ei)
            used_known.add(ki)

        new_bags = [eb for ei, eb in enumerate(exiting) if ei not in used_exit]
        matched_count = len(used_exit)
        new_count = len(new_bags)
        conf = (
            round(float(np.mean([b.confidence for b in new_bags])), 3)
            if new_bags
            else (0.90 if matched_count > 0 or not known else 0.80)
        )
        return {
            "track_id": tid,
            "entry_bag_count": len(known),
            "exit_bag_count": len(exiting),
            "matched_existing_count": matched_count,
            "new_bag_count": new_count,
            "new_bags": [b.to_dict() for b in new_bags],
            "confidence": conf,
        }


class HybridBagEngine:
    """YOLO11 (COCO backpack/handbag/suitcase) + plastik poşet kontur + sahiplik ayrımı."""

    def __init__(
        self,
        *,
        model_name: str = "yolo11n.pt",
        models_dir: Path | str = DEFAULT_MODELS_DIR,
        conf: float = 0.30,
        imgsz: int = 640,
        device: Optional[str] = None,
        match_threshold: float = 0.78,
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
        self.bag_class_map: Dict[int, str] = {}
        model_names = getattr(self.model, "names", None)
        if isinstance(model_names, dict):
            for cid, cname in model_names.items():
                low = str(cname).strip().lower()
                if low in BAG_CLASS_NAMES:
                    self.bag_class_map[int(cid)] = low
        if not self.bag_class_map:
            self.bag_class_map = dict(COCO_BAG_CLASSES)
        self.ownership = BagOwnershipTracker(match_threshold=match_threshold)
        self._ema_ms: Optional[float] = None

    def detect_bags_for_people(
        self,
        frame_bgr: np.ndarray,
        tracked_people: Sequence[Dict[str, Any]],
    ) -> Tuple[Dict[int, List[BagDetection]], float]:
        h, w = frame_bgr.shape[:2]
        frame_area = float(max(1, h * w))
        t0 = time.perf_counter()
        results = self.model.predict(
            frame_bgr,
            classes=list(self.bag_class_map.keys()),
            conf=self.conf,
            imgsz=self.imgsz,
            device=self.device,
            half=self.use_fp16,
            verbose=False,
        )
        inference_ms = (time.perf_counter() - t0) * 1000.0

        yolo_bags: List[BagDetection] = []
        if results and results[0].boxes is not None and len(results[0].boxes) > 0:
            boxes = results[0].boxes
            xyxy = boxes.xyxy.detach().cpu().numpy()
            confs = boxes.conf.detach().cpu().numpy()
            clss = boxes.cls.detach().cpu().numpy().astype(int)
            for box, score, cls_id in zip(xyxy, confs, clss):
                x1, y1 = max(0, int(box[0])), max(0, int(box[1]))
                x2, y2 = min(w, int(box[2])), min(h, int(box[3]))
                if x2 <= x1 + 4 or y2 <= y1 + 4:
                    continue
                yolo_bags.append(
                    BagDetection(
                        bbox=(x1, y1, x2, y2),
                        label=self.bag_class_map.get(int(cls_id), "handbag"),
                        confidence=float(score),
                        embedding=extract_bag_embedding(frame_bgr[y1:y2, x1:x2]),
                        rel_area=float(((x2 - x1) * (y2 - y1)) / frame_area),
                    )
                )

        per_person: Dict[int, List[BagDetection]] = {}
        for person in tracked_people:
            tid = int(person["track_id"])
            pb = tuple(int(v) for v in person["bbox"])
            assigned = [b for b in yolo_bags if _near_person(pb, b.bbox)]
            plastic = detect_plastic_bags_near_person(frame_bgr, pb)
            for p_bag in plastic:
                if not any(_iou(p_bag.bbox, a.bbox) >= 0.35 for a in assigned):
                    assigned.append(p_bag)
            per_person[tid] = assigned

        return per_person, inference_ms

    def process_frame(
        self,
        frame_bgr: np.ndarray,
        tracked_people: Sequence[Dict[str, Any]],
        *,
        entry_track_ids: Sequence[int] = (),
        exit_track_ids: Sequence[int] = (),
    ) -> Dict[str, Any]:
        bags_by_person, inf_ms = self.detect_bags_for_people(frame_bgr, tracked_people)
        self._ema_ms = inf_ms if self._ema_ms is None else (0.85 * self._ema_ms + 0.15 * inf_ms)

        for tid in entry_track_ids:
            self.ownership.record_entry_bags(int(tid), bags_by_person.get(int(tid), []))

        exit_reports: List[Dict[str, Any]] = []
        for tid in exit_track_ids:
            exit_reports.append(self.ownership.evaluate_exit(int(tid), bags_by_person.get(int(tid), [])))

        return {
            "bags_by_person": {str(k): [b.to_dict() for b in v] for k, v in bags_by_person.items()},
            "exit_reports": exit_reports,
            "inference_ms": round(inf_ms, 2),
            "inference_fps": round(1000.0 / max(1e-3, self._ema_ms), 2),
            "device": self.device,
            "use_fp16": self.use_fp16,
        }
