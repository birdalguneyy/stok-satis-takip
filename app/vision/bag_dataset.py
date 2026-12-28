"""Poşet adayı görsel onay ve GTX 1070 fine-tune veri seti yöneticisi."""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import cv2
import numpy as np

from app.config import TURKEY_TZ
from app.vision.gpu_runtime import probe_gpu_runtime
from app.vision.people_tracker import DEFAULT_MODELS_DIR, DEFAULT_YOLO_CONFIG_DIR

DEFAULT_BAG_DATASET_DIR = Path(r"E:\GallusVision\datasets\bags")
_SAFE_CID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,48}$")


class BagDatasetManager:
    """Poşet adayı görsellerini bekletme/onay/red ve YOLO fine-tune için yönetir."""

    def __init__(
        self,
        dataset_dir: Optional[Path | str] = None,
        *,
        models_dir: Optional[Path | str] = None,
        min_required_for_train: int = 40,
    ) -> None:
        self.dataset_dir = Path(dataset_dir) if dataset_dir else DEFAULT_BAG_DATASET_DIR
        self.models_dir = Path(models_dir) if models_dir else DEFAULT_MODELS_DIR
        self.min_required_for_train = max(2, int(min_required_for_train))

        self.pending_dir = self.dataset_dir / "pending"
        self.approved_images_dir = self.dataset_dir / "approved" / "images"
        self.approved_labels_dir = self.dataset_dir / "approved" / "labels"
        self.meta_path = self.dataset_dir / "meta.json"
        self.custom_model_path = self.models_dir / "gallus_bags_custom.pt"

        self._lock = threading.RLock()
        self._training_thread: Optional[threading.Thread] = None
        for d in (self.pending_dir, self.approved_images_dir, self.approved_labels_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._meta = self._load_meta()

    def _load_meta(self) -> Dict[str, Any]:
        default = {
            "approved_count": 0,
            "rejected_count": 0,
            "training_status": "idle",
            "training_message": "",
            "last_trained_at": None,
        }
        if not self.meta_path.is_file():
            return default
        try:
            raw = json.loads(self.meta_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                default.update(raw)
        except (OSError, ValueError):
            pass
        return default

    def _save_meta(self) -> None:
        self.dataset_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.meta_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._meta, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.meta_path)

    def _draw_preview(self, frame_bgr: np.ndarray, boxes: Sequence[Dict[str, Any]]) -> np.ndarray:
        canvas = frame_bgr.copy()
        for b in boxes:
            coords = b.get("bbox") or []
            if len(coords) != 4:
                continue
            x1, y1, x2, y2 = (int(coords[0]), int(coords[1]), int(coords[2]), int(coords[3]))
            cv2.rectangle(canvas, (x1, y1), (x2, y2), (40, 220, 90), 2)
            lbl = str(b.get("label") or "plastic_bag")
            conf = float(b.get("confidence") or 0.0)
            cv2.putText(
                canvas,
                f"{lbl} {conf:.2f}",
                (x1, max(16, y1 - 6)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.5,
                (40, 220, 90),
                2,
                cv2.LINE_AA,
            )
        return canvas

    def add_candidate(
        self,
        frame_bgr: np.ndarray,
        boxes: Sequence[Dict[str, Any]],
        *,
        source: str = "auto",
        camera_id: str = "cam_main",
    ) -> Dict[str, Any]:
        h, w = frame_bgr.shape[:2]
        cid = f"bag_{datetime.now(TURKEY_TZ).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        clean_boxes: List[Dict[str, Any]] = []
        for b in boxes:
            coords = b.get("bbox") or []
            if len(coords) != 4:
                continue
            x1 = max(0, min(w - 1, int(coords[0])))
            y1 = max(0, min(h - 1, int(coords[1])))
            x2 = max(x1 + 1, min(w, int(coords[2])))
            y2 = max(y1 + 1, min(h, int(coords[3])))
            clean_boxes.append(
                {
                    "bbox": [x1, y1, x2, y2],
                    "label": str(b.get("label") or "plastic_bag")[:32],
                    "confidence": round(float(b.get("confidence") or 0.5), 3),
                }
            )

        raw_path = self.pending_dir / f"{cid}.jpg"
        prev_path = self.pending_dir / f"{cid}_preview.jpg"
        meta_file = self.pending_dir / f"{cid}.json"

        cv2.imwrite(str(raw_path), frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
        preview = self._draw_preview(frame_bgr, clean_boxes)
        cv2.imwrite(str(prev_path), preview, [int(cv2.IMWRITE_JPEG_QUALITY), 88])

        item = {
            "candidate_id": cid,
            "camera_id": str(camera_id or "cam_main")[:40],
            "source": str(source or "auto")[:24],
            "width": w,
            "height": h,
            "boxes": clean_boxes,
            "skipped": False,
            "created_at": datetime.now(TURKEY_TZ).isoformat(timespec="seconds"),
        }
        meta_file.write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
        return item

    def list_pending(self, limit: int = 60) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for meta_file in sorted(self.pending_dir.glob("*.json")):
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("candidate_id"):
                    items.append(data)
            except (OSError, ValueError):
                continue
        items.sort(key=lambda x: (bool(x.get("skipped")), str(x.get("created_at") or "")))
        return items[: max(1, min(200, int(limit or 60)))]

    def get_preview_path(self, candidate_id: str) -> Optional[Path]:
        if not _SAFE_CID_RE.match(str(candidate_id or "")):
            return None
        prev_path = (self.pending_dir / f"{candidate_id}_preview.jpg").resolve()
        if prev_path.is_relative_to(self.pending_dir.resolve()) and prev_path.is_file():
            return prev_path
        raw_path = (self.pending_dir / f"{candidate_id}.jpg").resolve()
        if raw_path.is_relative_to(self.pending_dir.resolve()) and raw_path.is_file():
            return raw_path
        return None

    def get_summary(self) -> Dict[str, Any]:
        with self._lock:
            pending_count = sum(1 for _ in self.pending_dir.glob("*.json"))
            approved_files = sum(1 for _ in self.approved_images_dir.glob("*.jpg"))
            return {
                "pending_count": pending_count,
                "approved_count": max(int(self._meta.get("approved_count") or 0), approved_files),
                "rejected_count": int(self._meta.get("rejected_count") or 0),
                "min_required_for_train": self.min_required_for_train,
                "ready_to_train": approved_files >= self.min_required_for_train,
                "training_status": str(self._meta.get("training_status") or "idle"),
                "training_message": str(self._meta.get("training_message") or ""),
                "last_trained_at": self._meta.get("last_trained_at"),
                "active_custom_model": str(self.custom_model_path) if self.custom_model_path.is_file() else None,
            }

    def review_candidate(
        self,
        candidate_id: str,
        decision: str,
        *,
        custom_boxes: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        cid = str(candidate_id or "").strip()
        if not _SAFE_CID_RE.match(cid):
            return {"ok": False, "message": "Geçersiz aday görsel kimliği."}
        dec = str(decision or "").strip().lower()
        if dec not in ("approve", "reject", "skip"):
            return {"ok": False, "message": "Geçersiz karar (approve / reject / skip)."}

        meta_file = self.pending_dir / f"{cid}.json"
        raw_path = self.pending_dir / f"{cid}.jpg"
        prev_path = self.pending_dir / f"{cid}_preview.jpg"
        if not meta_file.is_file():
            return {"ok": False, "message": "Aday görsel bulunamadı."}

        with self._lock:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            if dec == "skip":
                data["skipped"] = True
                meta_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                return {"ok": True, "decision": "skip", "summary": self.get_summary()}

            if dec == "reject":
                for p in (meta_file, raw_path, prev_path):
                    p.unlink(missing_ok=True)
                self._meta["rejected_count"] = int(self._meta.get("rejected_count") or 0) + 1
                self._save_meta()
                return {"ok": True, "decision": "reject", "summary": self.get_summary()}

            # approve: normalize YOLO etiketi yaz (0 cx cy w h)
            w = max(1, int(data.get("width") or 1))
            h = max(1, int(data.get("height") or 1))
            boxes = list(custom_boxes) if custom_boxes is not None else list(data.get("boxes") or [])
            yolo_lines: List[str] = []
            for b in boxes:
                coords = b.get("bbox") or []
                if len(coords) != 4:
                    continue
                x1, y1, x2, y2 = (float(coords[0]), float(coords[1]), float(coords[2]), float(coords[3]))
                bw = max(1.0, x2 - x1)
                bh = max(1.0, y2 - y1)
                cx = max(0.0, min(1.0, (x1 + bw / 2.0) / w))
                cy = max(0.0, min(1.0, (y1 + bh / 2.0) / h))
                nw = max(0.001, min(1.0, bw / w))
                nh = max(0.001, min(1.0, bh / h))
                yolo_lines.append(f"0 {cx:.6f} {cy:.6f} {nw:.6f} {nh:.6f}")

            dst_img = self.approved_images_dir / f"{cid}.jpg"
            dst_lbl = self.approved_labels_dir / f"{cid}.txt"
            if raw_path.is_file():
                shutil.move(str(raw_path), str(dst_img))
            dst_lbl.write_text("\n".join(yolo_lines), encoding="utf-8")
            meta_file.unlink(missing_ok=True)
            prev_path.unlink(missing_ok=True)

            self._meta["approved_count"] = int(self._meta.get("approved_count") or 0) + 1
            self._save_meta()
            return {"ok": True, "decision": "approve", "label_lines": len(yolo_lines), "summary": self.get_summary()}

    def export_yolo_dataset_yaml(self) -> Path:
        imgs = sorted(self.approved_images_dir.glob("*.jpg"))
        split_idx = max(1, int(len(imgs) * 0.8)) if len(imgs) > 1 else len(imgs)
        train_imgs = imgs[:split_idx]
        val_imgs = imgs[split_idx:] if split_idx < len(imgs) else imgs

        train_txt = self.dataset_dir / "train.txt"
        val_txt = self.dataset_dir / "val.txt"
        yaml_path = self.dataset_dir / "dataset.yaml"

        train_txt.write_text("\n".join(str(p.resolve()) for p in train_imgs), encoding="utf-8")
        val_txt.write_text("\n".join(str(p.resolve()) for p in val_imgs), encoding="utf-8")
        yaml_content = "\n".join(
            [
                f"path: {self.dataset_dir.resolve()}",
                f"train: {train_txt.resolve()}",
                f"val: {val_txt.resolve()}",
                "names:",
                "  0: plastic_bag",
                "",
            ]
        )
        yaml_path.write_text(yaml_content, encoding="utf-8")
        return yaml_path

    def start_finetune_async(
        self,
        *,
        base_model: str = "yolo11n.pt",
        epochs: int = 40,
        imgsz: int = 640,
        force: bool = False,
    ) -> Dict[str, Any]:
        summary = self.get_summary()
        if summary["training_status"] == "running":
            return {"ok": False, "message": "Eğitim zaten devam ediyor.", "summary": summary}
        approved_files = list(self.approved_images_dir.glob("*.jpg"))
        if not force and len(approved_files) < self.min_required_for_train:
            return {
                "ok": False,
                "message": (
                    f"Eğitim için en az {self.min_required_for_train} onaylı görsel gerekli "
                    f"(şu an: {len(approved_files)})."
                ),
                "summary": summary,
            }

        yaml_path = self.export_yolo_dataset_yaml()
        self.models_dir.mkdir(parents=True, exist_ok=True)
        DEFAULT_YOLO_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("YOLO_CONFIG_DIR", str(DEFAULT_YOLO_CONFIG_DIR))

        with self._lock:
            self._meta["training_status"] = "running"
            self._meta["training_message"] = "GTX 1070 üzerinde poşet modeli eğitiliyor..."
            self._save_meta()

        def _worker() -> None:
            try:
                gpu = probe_gpu_runtime(run_kernel_check=False)
                device = gpu["device"]
                from ultralytics import YOLO  # type: ignore

                base_path = self.models_dir / base_model
                model = YOLO(str(base_path if base_path.is_file() else base_model))
                model.train(
                    data=str(yaml_path),
                    epochs=int(epochs),
                    imgsz=int(imgsz),
                    batch=8,
                    device=device,
                    half=False,
                    project=str(self.dataset_dir / "runs"),
                    name="gallus_bags",
                    exist_ok=True,
                    verbose=False,
                )
                best_pt = self.dataset_dir / "runs" / "gallus_bags" / "weights" / "best.pt"
                if best_pt.is_file():
                    shutil.copy2(str(best_pt), str(self.custom_model_path))
                with self._lock:
                    self._meta["training_status"] = "completed"
                    self._meta["training_message"] = "Eğitim tamamlandı. Özel poşet modeli hazır."
                    self._meta["last_trained_at"] = datetime.now(TURKEY_TZ).isoformat(timespec="seconds")
                    self._save_meta()
            except Exception as exc:
                with self._lock:
                    self._meta["training_status"] = "failed"
                    self._meta["training_message"] = f"Eğitim hatası: {exc}"
                    self._save_meta()

        self._training_thread = threading.Thread(target=_worker, name="BagDatasetTrain", daemon=True)
        self._training_thread.start()
        return {"ok": True, "message": "Eğitim arka planda başlatıldı.", "summary": self.get_summary()}
