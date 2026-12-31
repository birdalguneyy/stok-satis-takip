"""GTX 1070 (CUDA 12.6, FP32) canlı kamera analiz yöneticisi.

YOLO11s + ByteTrack kişi takibi, YOLOv8s-OIV7 poşet algılama, YuNet+SFace yüz eşleştirme
(çalışan hariç tutma + sohbet misafiri istisnası) ve fiş eşleştirme/kontrol motorunu
tek bir düşük-gürültülü, yüksek-doğruluklu canlı analiz hattında birleştirir.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from app.vision.bag_tracker import HybridBagEngine, OIV7_BAG_MODEL
from app.vision.cv_enhancements import BagHandoverDetector, KalmanCentroidSmoother, probe_installed_cv_libraries
from app.vision.face_recognition import CustomerFaceVault, FaceRecognitionEngine, SFACE_MODEL_NAME, YUNET_MODEL_NAME
from app.vision.gpu_runtime import probe_gpu_runtime
from app.vision.people_tracker import DEFAULT_MODELS_DIR, DEFAULT_YOLO_CONFIG_DIR, EntryLine, YoloByteTrackPeopleCounter
from app.vision.receipt_matcher import ReceiptCheckEngine

logger = logging.getLogger(__name__)


def is_gpu_vision_available() -> bool:
    """E:\\GallusVision GPU ortamı (CUDA + ultralytics + modeller) mevcutsa True döner."""
    try:
        gpu = probe_gpu_runtime(run_kernel_check=False)
        if not gpu.get("cuda_available"):
            return False
        import ultralytics  # noqa: F401
        return (DEFAULT_MODELS_DIR / "yolo11s.pt").is_file() or (DEFAULT_MODELS_DIR / "yolo11n.pt").is_file()
    except Exception:
        return False


class LiveGpuAnalyzer:
    """Canlı RTSP karelerinde YOLO11s + ByteTrack + OIV7 poşet + YuNet/SFace + Fiş Kontrol hattı."""

    def __init__(
        self,
        *,
        entry_line: Optional[EntryLine] = None,
        face_vault: Optional[CustomerFaceVault] = None,
        match_window_sec: float = 300.0,
        min_dwell_for_check_sec: float = 8.0,
        bag_interval_sec: float = 0.5,
        face_interval_sec: float = 1.0,
        people_model: Optional[str] = None,
        enable_bags: bool = True,
        enable_faces: bool = True,
        camera_id: str = "cam_main",
    ) -> None:
        DEFAULT_YOLO_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("YOLO_CONFIG_DIR", str(DEFAULT_YOLO_CONFIG_DIR))

        self.camera_id = camera_id
        self.min_dwell_for_check_sec = float(min_dwell_for_check_sec)
        self.bag_interval_sec = float(bag_interval_sec)
        self.face_interval_sec = float(face_interval_sec)
        self._lock = threading.RLock()

        chosen_people = people_model or (
            "yolo11s.pt" if (DEFAULT_MODELS_DIR / "yolo11s.pt").is_file() else "yolo11n.pt"
        )
        self.people_model_name = chosen_people
        self.people = YoloByteTrackPeopleCounter(
            model_name=chosen_people,
            models_dir=DEFAULT_MODELS_DIR,
            entry_line=entry_line or EntryLine(),
            imgsz=640,
        )

        self.bag_engine: Optional[HybridBagEngine] = None
        if enable_bags:
            bag_model = OIV7_BAG_MODEL if (DEFAULT_MODELS_DIR / OIV7_BAG_MODEL).is_file() else "yolo11n.pt"
            try:
                self.bag_engine = HybridBagEngine(model_name=bag_model, models_dir=DEFAULT_MODELS_DIR, imgsz=640)
            except Exception as exc:
                logger.warning("GPU poşet motoru yüklenemedi: %s", exc)

        self.face_engine: Optional[FaceRecognitionEngine] = None
        if enable_faces and (
            (DEFAULT_MODELS_DIR / YUNET_MODEL_NAME).is_file()
            and (DEFAULT_MODELS_DIR / SFACE_MODEL_NAME).is_file()
        ):
            try:
                self.face_engine = FaceRecognitionEngine(vault=face_vault, models_dir=DEFAULT_MODELS_DIR)
            except Exception as exc:
                logger.warning("GPU yüz motoru yüklenemedi: %s", exc)

        self.receipt_engine = ReceiptCheckEngine(match_window_sec=match_window_sec, ring_maxlen=30)

        self._last_bag_ts = 0.0
        self._last_face_ts = 0.0
        self._staff_track_ids: set[int] = set()
        self._guest_track_ids: set[int] = set()
        self._track_labels: Dict[int, str] = {}
        self._track_entry_ts: Dict[int, float] = {}
        self._track_has_new_bag: Dict[int, bool] = {}
        self._track_bag_conf: Dict[int, float] = {}
        self._track_bag_handover_ts: Dict[int, float] = {}
        self._recent_exit_history: List[Dict[str, Any]] = []
        self._total_customer_exits = 0
        self._receipted_customer_exits = 0
        self._unreceipted_customer_exits = 0
        self._fps = 0.0
        self.centroid_smoother = KalmanCentroidSmoother()
        self.handover_detector = BagHandoverDetector()
        self.vision_libraries = probe_installed_cv_libraries()

    def update_entry_line(self, x_norm: float, inside_side: str = "left") -> None:
        with self._lock:
            self.people.counter.entry_line.p1 = (float(x_norm), 0.08)
            self.people.counter.entry_line.p2 = (float(x_norm), 0.92)
            self.people.counter.entry_line.inside_side = inside_side

    def record_sale(
        self,
        *,
        sale_id: str | int,
        receipt_no: str,
        total_amount: float,
        item_count: int = 1,
        sold_ts: Optional[float] = None,
        cashier_name: Optional[str] = None,
    ) -> None:
        self.receipt_engine.register_sale(
            sale_id=sale_id,
            receipt_no=receipt_no,
            total_amount=total_amount,
            item_count=item_count,
            sold_ts=float(sold_ts if sold_ts is not None else time.time()),
            cashier_name=cashier_name,
        )

    def record_late_sale(
        self,
        *,
        sale_id: str | int,
        receipt_no: str,
        total_amount: float,
        item_count: int = 1,
        sold_ts: Optional[float] = None,
        match_window_sec: float = 600.0,
    ) -> Optional[Dict[str, Any]]:
        ts = float(sold_ts if sold_ts is not None else time.time())
        self.record_sale(sale_id=sale_id, receipt_no=receipt_no, total_amount=total_amount, item_count=item_count, sold_ts=ts)
        with self._lock:
            self._recent_exit_history = [x for x in self._recent_exit_history if (ts - float(x.get("exit_ts") or 0.0)) <= max(1800.0, match_window_sec)]
            for ex in reversed(self._recent_exit_history):
                if not ex.get("matched") and -15.0 <= (ts - float(ex.get("exit_ts") or 0.0)) <= match_window_sec:
                    ex["matched"] = True
                    ex["receipt_no"] = receipt_no
                    ex["sale_id"] = sale_id
                    if self._unreceipted_customer_exits > 0:
                        self._unreceipted_customer_exits -= 1
                    self._receipted_customer_exits += 1
                    return dict(ex)
        return None

    def _run_face_pass(self, frame_bgr: np.ndarray, active_tracks: List[Dict[str, Any]]) -> None:
        if self.face_engine is None or not self.face_engine.vault.list_profiles():
            return
        fh, fw = frame_bgr.shape[:2]
        for tr in active_tracks:
            tid = int(tr["track_id"])
            if tid in self._staff_track_ids or tid in self._guest_track_ids:
                continue
            x1, y1, x2, y2 = [int(v) for v in tr["bbox"]]
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(fw, x2), min(fh, y2)
            y_face_end = min(y2, y1 + max(32, int((y2 - y1) * 0.65)))
            if (x2 - x1) < 32 or (y_face_end - y1) < 32:
                continue
            crop = frame_bgr[y1:y_face_end, x1:x2]
            try:
                res = self.face_engine.identify_frame(crop)
            except Exception:
                continue
            matches = res.get("matches") or []
            if not matches:
                continue
            hit = max(matches, key=lambda m: float(m.get("similarity") or 0.0))
            p_type = str(hit.get("profile_type") or "customer")
            self._track_labels[tid] = str(hit.get("display_name") or "")
            if p_type == "staff":
                self._staff_track_ids.add(tid)
            elif p_type == "guest":
                self._guest_track_ids.add(tid)

    def process_frame(self, frame_bgr: np.ndarray, *, now_epoch: Optional[float] = None) -> Dict[str, Any]:
        ts = float(now_epoch if now_epoch is not None else time.time())
        with self._lock:
            self.receipt_engine.push_frame(frame_bgr)
            people_res = self.people.process_frame(
                frame_bgr,
                now_ts=ts,
                exclude_track_ids=self._staff_track_ids,
            )
            self._fps = float(people_res.get("inference_fps") or 0.0)
            active_tracks = people_res.get("active_tracks") or []

            for tr in active_tracks:
                tid = int(tr["track_id"])
                bx = tr["bbox"]
                cx, cy = (float(bx[0]) + float(bx[2])) * 0.5, (float(bx[1]) + float(bx[3])) * 0.5
                sx, sy = self.centroid_smoother.smooth(tid, cx, cy)
                tr["smoothed_centroid"] = (sx, sy)

            for tid in people_res.get("new_entries") or []:
                self._track_entry_ts[int(tid)] = ts

            if self.face_engine is not None and active_tracks and (ts - self._last_face_ts) >= self.face_interval_sec:
                self._last_face_ts = ts
                self._run_face_pass(frame_bgr, active_tracks)

            new_bag_handovers: List[Dict[str, Any]] = []
            staff_bboxes = [
                tuple(int(v) for v in tr["bbox"])
                for tr in active_tracks
                if int(tr["track_id"]) in self._staff_track_ids
            ]

            if self.bag_engine is not None and active_tracks and (ts - self._last_bag_ts) >= self.bag_interval_sec:
                self._last_bag_ts = ts
                tracked_people_dicts: List[Dict[str, Any]] = []
                entry_ids: List[int] = [int(t) for t in (people_res.get("new_entries") or []) if int(t) not in self._staff_track_ids]
                exit_ids: List[int] = [int(t) for t in (people_res.get("new_exits") or []) if int(t) not in self._staff_track_ids]
                for tr in active_tracks:
                    tid = int(tr["track_id"])
                    if tid in self._staff_track_ids:
                        continue
                    bx = tuple(int(v) for v in tr["bbox"])
                    tracked_people_dicts.append({"track_id": tid, "bbox": (bx[0], bx[1], bx[2], bx[3])})
                if tracked_people_dicts or entry_ids or exit_ids:
                    try:
                        bag_res = self.bag_engine.process_frame(
                            frame_bgr,
                            tracked_people_dicts,
                            entry_track_ids=entry_ids,
                            exit_track_ids=exit_ids,
                        )
                        bags_map = bag_res.get("bags_by_person") or {}
                        for e_tid in entry_ids:
                            self.handover_detector.record_entry_bag_state(e_tid, bool(bags_map.get(str(e_tid))))
                        fh, fw = frame_bgr.shape[:2]
                        for tr_d in tracked_people_dicts:
                            ctid = int(tr_d["track_id"])
                            cbags = bags_map.get(str(ctid)) or []
                            if cbags:
                                # İlk görüldüğü saniye içerideyken henüz kayıt yoksa sonradan oluşan poşet olarak değerlendir
                                hv = self.handover_detector.evaluate(
                                    track_id=ctid,
                                    bbox=tr_d["bbox"],
                                    bags=cbags,
                                    staff_bboxes=staff_bboxes,
                                    frame_shape=(fh, fw),
                                    now_epoch=ts,
                                    customer_label=self._track_labels.get(ctid),
                                )
                                if hv is not None:
                                    self._track_has_new_bag[ctid] = True
                                    self._track_bag_conf[ctid] = max(self._track_bag_conf.get(ctid, 0.0), float(hv["confidence"]))
                                    self._track_bag_handover_ts[ctid] = ts
                                    new_bag_handovers.append(hv)
                        for rep in (bag_res.get("exit_reports") or []):
                            ptid = int(rep["track_id"])
                            if int(rep.get("new_bag_count") or 0) > 0:
                                self._track_has_new_bag[ptid] = True
                                bag_confs = [float(b.get("confidence") or 0.70) for b in (rep.get("new_bags") or [])]
                                self._track_bag_conf[ptid] = max(
                                    self._track_bag_conf.get(ptid, 0.0),
                                    max(bag_confs) if bag_confs else float(rep.get("confidence") or 0.70),
                                )
                    except Exception as exc:
                        logger.debug("GPU poşet analizi uyarısı: %s", exc)
            elif self.bag_engine is not None and (people_res.get("new_entries") or people_res.get("new_exits")):
                # Ensure entry/exit bags are never missed between throttled bag intervals
                entry_ids = [int(t) for t in (people_res.get("new_entries") or []) if int(t) not in self._staff_track_ids]
                exit_ids = [int(t) for t in (people_res.get("new_exits") or []) if int(t) not in self._staff_track_ids]
                tracked_people_dicts = [
                    {"track_id": int(tr["track_id"]), "bbox": tuple(int(v) for v in tr["bbox"])}
                    for tr in active_tracks
                    if int(tr["track_id"]) not in self._staff_track_ids
                ]
                if entry_ids or exit_ids:
                    try:
                        bag_res = self.bag_engine.process_frame(
                            frame_bgr,
                            tracked_people_dicts,
                            entry_track_ids=entry_ids,
                            exit_track_ids=exit_ids,
                        )
                        for rep in (bag_res.get("exit_reports") or []):
                            ptid = int(rep["track_id"])
                            if int(rep.get("new_bag_count") or 0) > 0:
                                self._track_has_new_bag[ptid] = True
                                bag_confs = [float(b.get("confidence") or 0.70) for b in (rep.get("new_bags") or [])]
                                self._track_bag_conf[ptid] = max(
                                    self._track_bag_conf.get(ptid, 0.0),
                                    max(bag_confs) if bag_confs else float(rep.get("confidence") or 0.70),
                                )
                    except Exception as exc:
                        logger.debug("GPU giriş/çıkış poşet analizi uyarısı: %s", exc)

            receipt_alerts: List[Dict[str, Any]] = []
            for tid_raw in people_res.get("new_exits") or []:
                tid = int(tid_raw)
                if tid in self._staff_track_ids or tid in self._guest_track_ids:
                    continue
                entry_ts = self._track_entry_ts.get(tid, ts - 1.0)
                dwell_sec = max(0.0, ts - entry_ts)
                has_new_bag = bool(self._track_has_new_bag.get(tid, False))
                if dwell_sec < self.min_dwell_for_check_sec and not has_new_bag:
                    continue

                self._total_customer_exits += 1
                eval_res = self.receipt_engine.evaluate_customer_exit(
                    track_id=tid,
                    entry_ts=entry_ts,
                    exit_ts=ts,
                    net_items_taken=1 if dwell_sec >= self.min_dwell_for_check_sec else 0,
                    new_bag_count=1 if has_new_bag else 0,
                    shelf_confidence=0.68 if dwell_sec >= self.min_dwell_for_check_sec else 0.0,
                    bag_confidence=self._track_bag_conf.get(tid, 0.72 if has_new_bag else 0.0),
                    camera_id=self.camera_id,
                )
                hv_ts = self._track_bag_handover_ts.get(tid)
                if eval_res["status"] == "receipt_matched":
                    self._receipted_customer_exits += 1
                    self._recent_exit_history.append({"track_id": tid, "exit_ts": ts, "handover_ts": hv_ts, "matched": True})
                elif eval_res["status"] == "alert_raised" and eval_res.get("alert"):
                    self._unreceipted_customer_exits += 1
                    self._recent_exit_history.append({"track_id": tid, "exit_ts": ts, "handover_ts": hv_ts, "matched": False})
                    alert = dict(eval_res["alert"])
                    alert["dwell_sec"] = round(dwell_sec, 1)
                    alert["customer_label"] = self._track_labels.get(tid) or f"Müşteri #{tid}"
                    if hv_ts is not None:
                        alert["bag_handover_ts"] = hv_ts
                    receipt_alerts.append(alert)

                self._track_entry_ts.pop(tid, None)
                self._track_has_new_bag.pop(tid, None)
                self._track_bag_conf.pop(tid, None)
                self._track_bag_handover_ts.pop(tid, None)
                self._track_labels.pop(tid, None)
                self.handover_detector.clear_track(tid)
                self.centroid_smoother.drop(tid)

            return {
                "vision_engine": f"GPU {self.people_model_name} + ByteTrack (GTX 1070)",
                "fps": round(self._fps, 2),
                "entries": people_res.get("entries", 0),
                "exits": people_res.get("exits", 0),
                "new_entry_ids": [int(t) for t in (people_res.get("new_entries") or [])],
                "new_exit_ids": [int(t) for t in (people_res.get("new_exits") or [])],
                "track_labels": {str(k): v for k, v in self._track_labels.items()},
                "passerbys": people_res.get("passerbys", 0),
                "current_inside": people_res.get("current_inside", 0),
                "new_bag_handovers": new_bag_handovers,
                "receipt_alerts": receipt_alerts,
                **self.get_metrics(),
            }

    def get_metrics(self) -> Dict[str, Any]:
        with self._lock:
            total = self._total_customer_exits
            rate = round((self._unreceipted_customer_exits / total) * 100.0, 1) if total > 0 else 0.0
            return {
                "vision_engine": f"GPU {self.people_model_name} + ByteTrack (GTX 1070)",
                "gpu_fps": round(self._fps, 2),
                "total_customer_exits": total,
                "receipted_customer_exits": self._receipted_customer_exits,
                "unreceipted_customer_exits": self._unreceipted_customer_exits,
                "unreceipted_exit_rate_pct": rate,
                "vision_libraries": self.vision_libraries,
            }
