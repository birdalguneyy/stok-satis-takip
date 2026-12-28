"""Aşama 6: Fiş kontrol uyarısı — satış eşleştirme, güven skoru ve AES-256 şifreli kısa klip."""

from __future__ import annotations

import threading
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Deque, Dict, List, Optional

import numpy as np

from app.config import TURKEY_TZ
from app.vision.encrypted_recorder import EncryptedClipRecorder


def _now_iso() -> str:
    return datetime.now(TURKEY_TZ).isoformat(timespec="seconds")


@dataclass
class SaleRecord:
    """POS satış uygulamasından eşleştirme havuzuna eklenen fiş kaydı."""

    sale_id: str
    receipt_no: str
    total_amount: float
    item_count: int
    sold_ts: float
    cashier_name: Optional[str] = None
    matched_track_id: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ReceiptCheckAlert:
    """Tarafsız 'Fiş Kontrol Et' uyarısı (asla hırsızlık etiketi kullanılmaz)."""

    alert_id: str
    camera_id: str
    track_id: int
    net_items_taken: int
    new_bag_count: int
    confidence: float
    message: str
    clip_rel_path: Optional[str] = None
    clip_path: Optional[str] = None
    kind: str = "receipt_check_alert"
    title: str = "Fiş Kontrol Et"
    status: str = "pending_review"  # "pending_review" | "receipt_verified" | "no_sale_confirmed" | "false_alarm"
    created_at: str = field(default_factory=_now_iso)
    resolved_by: Optional[str] = None
    resolved_at: Optional[str] = None
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ReceiptCheckEngine:
    """Ürün alan veya yeni poşetle çıkan kişiyi satış fişiyle eşleştirir; eşleşmezse şifreli klip üretir."""

    VALID_DECISIONS = ("receipt_verified", "no_sale_confirmed", "false_alarm")

    def __init__(
        self,
        *,
        recorder: Optional[EncryptedClipRecorder] = None,
        match_window_sec: float = 180.0,
        grace_after_exit_sec: float = 10.0,
        ring_maxlen: int = 45,
        clip_fps: float = 10.0,
    ) -> None:
        self.recorder = recorder
        self.match_window_sec = float(match_window_sec)
        self.grace_after_exit_sec = float(grace_after_exit_sec)
        self.clip_fps = float(clip_fps)
        self._frame_ring: Deque[np.ndarray] = deque(maxlen=max(5, int(ring_maxlen)))
        self._sales: List[SaleRecord] = []
        self._alerts: List[ReceiptCheckAlert] = []
        self._lock = threading.RLock()

    def push_frame(self, frame_bgr: np.ndarray) -> None:
        with self._lock:
            self._frame_ring.append(frame_bgr.copy())

    def register_sale(
        self,
        *,
        sale_id: str | int,
        receipt_no: str,
        total_amount: float,
        item_count: int,
        sold_ts: float,
        cashier_name: Optional[str] = None,
    ) -> SaleRecord:
        rec = SaleRecord(
            sale_id=str(sale_id),
            receipt_no=str(receipt_no or f"FIS-{sale_id}"),
            total_amount=round(float(total_amount), 2),
            item_count=max(1, int(item_count or 1)),
            sold_ts=float(sold_ts),
            cashier_name=str(cashier_name)[:60] if cashier_name else None,
        )
        with self._lock:
            self._sales.append(rec)
            # Eski satış kayıtlarını sınırla
            cutoff = float(sold_ts) - max(self.match_window_sec * 4.0, 900.0)
            self._sales = [s for s in self._sales if s.sold_ts >= cutoff][-200:]
        return rec

    def _compute_confidence(
        self,
        *,
        net_items_taken: int,
        new_bag_count: int,
        shelf_confidence: float,
        bag_confidence: float,
    ) -> float:
        has_shelf = net_items_taken > 0
        has_bag = new_bag_count > 0
        s_conf = max(0.0, min(1.0, float(shelf_confidence))) or (0.68 if has_shelf else 0.0)
        b_conf = max(0.0, min(1.0, float(bag_confidence))) or (0.65 if has_bag else 0.0)
        if has_shelf and has_bag:
            # İki bağımsız ipucu birleşimi: 1 - (1-s)*(1-b)
            return round(min(0.97, 1.0 - (1.0 - s_conf) * (1.0 - b_conf)), 3)
        if has_shelf:
            return round(min(0.92, s_conf), 3)
        return round(min(0.90, b_conf), 3)

    def evaluate_customer_exit(
        self,
        *,
        track_id: int,
        entry_ts: float,
        exit_ts: float,
        net_items_taken: int = 0,
        new_bag_count: int = 0,
        shelf_confidence: float = 0.0,
        bag_confidence: float = 0.0,
        camera_id: str = "cam_main",
    ) -> Dict[str, Any]:
        tid = int(track_id)
        items_n = max(0, int(net_items_taken))
        bags_n = max(0, int(new_bag_count))
        if items_n <= 0 and bags_n <= 0:
            return {"status": "no_items", "alert": None, "matched_sale": None}

        win_start = max(float(entry_ts) - 15.0, float(exit_ts) - self.match_window_sec)
        win_end = float(exit_ts) + self.grace_after_exit_sec

        with self._lock:
            candidates = [
                s for s in self._sales if s.matched_track_id is None and win_start <= s.sold_ts <= win_end
            ]
            if candidates:
                # Çıkış anına en yakın satış fişini tekil olarak tüket
                matched = min(candidates, key=lambda s: abs(float(exit_ts) - s.sold_ts))
                matched.matched_track_id = tid
                return {
                    "status": "receipt_matched",
                    "alert": None,
                    "matched_sale": matched.to_dict(),
                }

            frames = list(self._frame_ring)

        confidence = self._compute_confidence(
            net_items_taken=items_n,
            new_bag_count=bags_n,
            shelf_confidence=shelf_confidence,
            bag_confidence=bag_confidence,
        )

        reasons: List[str] = []
        if items_n > 0:
            reasons.append(f"{items_n} ürün raftan alındı")
        if bags_n > 0:
            reasons.append(f"{bags_n} yeni poşet algılandı")
        reason_text = " ve ".join(reasons)
        message = f"Kişi #{tid}: {reason_text}; eşleşen fiş bulunamadı. Lütfen fiş kontrolü yapın."

        clip_rel = None
        clip_path = None
        if self.recorder is not None and frames:
            saved = self.recorder.write_encrypted_clip(
                frames,
                camera_id=camera_id,
                fps=self.clip_fps,
                tag="receipt_check",
                extra_meta={"track_id": tid, "net_items_taken": items_n, "new_bag_count": bags_n},
            )
            clip_rel = saved["rel_path"]
            clip_path = saved["path"]

        alert = ReceiptCheckAlert(
            alert_id=f"rc_{uuid.uuid4().hex[:10]}",
            camera_id=str(camera_id or "cam_main"),
            track_id=tid,
            net_items_taken=items_n,
            new_bag_count=bags_n,
            confidence=confidence,
            message=message,
            clip_rel_path=clip_rel,
            clip_path=clip_path,
        )
        with self._lock:
            self._alerts.append(alert)
            self._alerts = self._alerts[-300:]

        return {
            "status": "alert_raised",
            "alert": alert.to_dict(),
            "matched_sale": None,
        }

    def list_alerts(self, *, include_resolved: bool = False) -> List[Dict[str, Any]]:
        with self._lock:
            items = self._alerts if include_resolved else [a for a in self._alerts if a.status == "pending_review"]
            return [a.to_dict() for a in reversed(items)]

    def resolve_alert(
        self,
        alert_id: str,
        decision: str,
        *,
        resolved_by: str = "Kasiyer",
        note: str = "",
    ) -> Dict[str, Any]:
        dec = str(decision or "").strip()
        if dec not in self.VALID_DECISIONS:
            return {"ok": False, "message": "Geçersiz karar."}
        with self._lock:
            for alert in self._alerts:
                if alert.alert_id == alert_id:
                    alert.status = dec
                    alert.resolved_by = str(resolved_by or "Kasiyer")[:60]
                    alert.resolved_at = _now_iso()
                    alert.note = str(note or "")[:240]
                    return {"ok": True, "alert": alert.to_dict()}
        return {"ok": False, "message": "Uyarı kaydı bulunamadı."}
