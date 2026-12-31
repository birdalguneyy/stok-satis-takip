"""Tapo TC71 (ve C200/C210/ONVIF RTSP ailesi) Yerel Ağ Güvenlik Kamerası,
Bilgisayara MP4/Anlık Görüntü Kaydedici, Fiş-Müşteri Eşleştirici ve
Raf Ürün Eksilmesi + Müşteri Çıkışı Sonrası 5 Dakika Fişsiz Çıkış (Hırsızlık) Uyarı Servisi.

Güvenlik Kuralları:
- RTSP akışı YALNIZCA yerel ağ (LAN: 192.168.x.x / 10.x.x.x / 172.16-31.x.x / localhost) üzerinden bağlanır.
- Kamera kullanıcı adı / şifresi kaynak koda asla gömülmez ve API yanıtlarında düz metin döndürülmez.
- Video dosyaları (.mp4) ve kareler (.jpg) yalnızca mağaza bilgisayarında yerel klasöre kaydedilir;
  Render veya Firestore'a ikili video verisi yüklenmez (0 bulut bant genişliği).
- Raftan ürün eksilmesi stoktan otomatik düşmez; müşteri çıkışından itibaren 5 dakika içinde
  fiş kesilmezse Patron'a inceleme/hırsızlık uyarısı bildirimi gönderir.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import shutil
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.config import DATA_DIR, TURKEY_TZ, get_turkey_now, get_turkey_now_str
from app.services.vision_pipeline import (
    AutoSceneLayoutDetector,
    AutoStaffLearner,
    CustomerProfileBank,
    PTZZoneTracker,
    PersonAndBagTracker,
    StaffReIDBank,
    assess_frame_quality,
    configure_hardware_acceleration,
    extract_person_embedding,
)

logger = logging.getLogger(__name__)

_LAN_HOST_RE = re.compile(
    r"^(192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|127\.0\.0\.1|localhost|[a-z0-9.-]+\.local)$",
    re.IGNORECASE,
)

DEFAULT_SHELF_ZONES: List[Dict[str, Any]] = [
    {
        "id": "raf-mama-ana",
        "name": "Ana Mama & Ürün Rafı",
        "x": 0.06,
        "y": 0.14,
        "w": 0.54,
        "h": 0.68,
    }
]

DEFAULT_EXIT_ZONE: Dict[str, Any] = {
    "id": "kapi-cikis",
    "name": "Mağaza Çıkış Kapısı",
    "x": 0.66,
    "y": 0.08,
    "w": 0.30,
    "h": 0.82,
}

DEFAULT_OUTSIDE_ZONE: Dict[str, Any] = {
    "id": "dis-kisim",
    "name": "Kapı Dış Kısım",
    "x": 0.78,
    "y": 0.12,
    "w": 0.22,
    "h": 0.76,
}

DEFAULT_FLOOR_ZONE: Dict[str, Any] = {
    "id": "zemin-alani",
    "name": "Mağaza Zemin Alanı",
    "x": 0.10,
    "y": 0.56,
    "w": 0.58,
    "h": 0.40,
}


def trigger_bip_bip_alarm(repeat: int = 2, freq_hz: int = 1850, duration_ms: int = 180, pause_ms: int = 110) -> bool:
    """Ödemesiz / fişsiz çıkış veya hırsızlık anında arka planda 'bip bip' sesli alarm çalar."""
    def _run_beep() -> None:
        try:
            import winsound
            for i in range(max(1, min(6, int(repeat)))):
                winsound.Beep(int(freq_hz), int(duration_ms))
                if i < repeat - 1:
                    time.sleep(pause_ms / 1000.0)
        except Exception:
            try:
                # Yedek konsol zili
                print("\a\a", end="", flush=True)
            except Exception:
                pass

    try:
        t = threading.Thread(target=_run_beep, name="TapoBipBipAlarm", daemon=True)
        t.start()
        return True
    except Exception:
        return False


def is_valid_lan_camera_host(host: str) -> bool:
    clean = str(host or "").strip()
    if not clean:
        return False
    return bool(_LAN_HOST_RE.match(clean))


def build_tapo_rtsp_url(
    *,
    host: str,
    username: str = "",
    password: str = "",
    rtsp_port: int = 554,
    stream_path: str = "/stream1",
) -> str:
    clean_host = str(host or "").strip()
    if not is_valid_lan_camera_host(clean_host):
        raise ValueError("Güvenlik politikası: Tapo kamera adresi yalnızca yerel ağ (LAN IP) olabilir.")
    port = max(1, min(65535, int(rtsp_port or 554)))
    path = "/" + str(stream_path or "/stream1").strip().lstrip("/")
    user_enc = urllib.parse.quote(str(username or "").strip(), safe="")
    pass_enc = urllib.parse.quote(str(password or ""), safe="")
    auth_part = f"{user_enc}:{pass_enc}@" if user_enc else ""
    return f"rtsp://{auth_part}{clean_host}:{port}{path}"


def recording_person_tracks(tracks, detected_people, ts):
    """Confirm fresh foreground tracks with an independent person detector."""
    matched = []
    for track in tracks:
        if track.last_side != "inside" or ts - track.last_seen_epoch > 0.6 or ts - track.first_seen_epoch < 0.6:
            continue
        x, y, w, h = track.box
        for px, py, pw, ph in detected_people:
            overlap = max(0, min(x + w, px + pw) - max(x, px)) * max(0, min(y + h, py + ph) - max(y, py))
            if overlap >= 0.35 * min(w * h, pw * ph):
                matched.append(track)
                break
    return matched


class MotionRecordingPolicy:
    """Debounce movement, distinguish active cleaning, and bound each clip."""

    def __init__(self):
        self.motion_frames = 0
        self.cleaning_frames = 0
        self.last_motion = None
        self.last_cleaning = None

    def mode(self, now, *, motion, cleaning):
        self.motion_frames = self.motion_frames + 1 if motion else 0
        self.cleaning_frames = self.cleaning_frames + 1 if motion and cleaning else 0
        if self.motion_frames >= 3:
            self.last_motion = now
        if self.cleaning_frames >= 5:
            self.last_cleaning = now
        if self.last_motion is None or now - self.last_motion > 4:
            return None
        if self.last_cleaning is not None and now - self.last_cleaning <= 5:
            return "cleaning"
        return "motion"


class TapoGuardianEngine:
    """Tapo TC71 RTSP yerel kayıt, müşteri-fiş eşleştirme ve raf ürün eksilmesi takip motoru."""

    def __init__(
        self,
        *,
        storage_dir: Optional[Path] = None,
        on_theft_alert: Optional[Callable[[Dict[str, Any]], None]] = None,
        desktop_recording: bool = False,
    ) -> None:
        self.desktop_recording = desktop_recording
        self.storage_dir = Path(storage_dir) if storage_dir else (DATA_DIR / "camera_recordings")
        if desktop_recording:
            self.storage_dir = self.storage_dir.resolve()
            if self.storage_dir.drive.casefold() != "e:":
                raise ValueError("Kamera kayıtları için E: diski gerekli.")
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.storage_dir / "tapo_tc71_config.json"
        self.events_path = self.storage_dir / "tapo_tc71_events.json"
        self.staff_profiles_path = self.storage_dir / "staff_profiles.json"
        self.customer_profiles_path = self.storage_dir / "customer_profiles.json"
        self.auto_staff_candidates_path = self.storage_dir / "auto_staff_candidates.json"
        self._continuous_index_path = self.storage_dir / "continuous_recordings_index.json"
        self.on_theft_alert = on_theft_alert

        self._lock = threading.RLock()
        self._hw_info: Dict[str, Any] = configure_hardware_acceleration()
        self._config: Dict[str, Any] = self._load_config()
        if self.desktop_recording:
            self._apply_desktop_recording_policy(self._config)
        self._events: List[Dict[str, Any]] = self._load_events()
        self._continuous_segments: List[Dict[str, Any]] = self._load_continuous_index()
        self._active_segment: Optional[Dict[str, Any]] = None
        self._last_index_flush_epoch: float = 0.0
        self._pending_pickups: List[Dict[str, Any]] = [
            e for e in self._events
            if e.get("kind") == "shelf_pickup" and e.get("status") in ("waiting_customer_exit", "waiting_receipt")
        ]
        if self.desktop_recording:
            self._pending_pickups.clear()
        self._recent_sales: List[Dict[str, Any]] = []
        self._pos_prompts: List[Dict[str, Any]] = []
        self._pending_interventions: List[Dict[str, Any]] = []

        self._staff_bank = StaffReIDBank(
            self.staff_profiles_path,
            similarity_threshold=float(self._config.get("staff_match_threshold") or 0.80),
        )
        self._customer_bank = CustomerProfileBank(
            self.customer_profiles_path,
            similarity_threshold=0.78,
        )
        self._auto_staff_learner = AutoStaffLearner(self.auto_staff_candidates_path)
        self._scene_detector = AutoSceneLayoutDetector()
        self._ptz_tracker = PTZZoneTracker()
        self._person_tracker = PersonAndBagTracker(
            staff_bank=self._staff_bank,
            door_line_x_norm=float(self._config.get("door_line_x") or 0.66),
            outside_side=str(self._config.get("outside_side") or "right"),
        )

        self._worker_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._connected = False
        self._last_frame_at: Optional[str] = None
        self._last_error: Optional[str] = None
        self._latest_jpeg: Optional[bytes] = None
        self._latest_frame_bgr: Any = None
        self._latest_full_frame_bgr: Any = None
        self._recent_frames_ring: collections.deque = collections.deque(maxlen=50)
        self._broom_detected_until: float = 0.0
        self._active_cleaning_tool: Optional[str] = None
        self._cleaning_confidence: float = 0.0
        self._last_cleaning_event_epoch: float = 0.0
        self._last_tamper_event_epoch: float = 0.0
        self._last_face_check_epoch: float = 0.0
        self._face_vault: Any = None
        self._face_engine: Any = None
        self._face_init_attempted: bool = False
        self._face_matched_tracks: Dict[int, Dict[str, Any]] = {}
        self._last_body_enrich_epoch: Dict[str, float] = {}
        self._gpu_analyzer: Any = None
        self._gpu_init_attempted: bool = False
        self._gpu_metrics: Dict[str, Any] = {}
        self._last_receipt_check_epoch: float = 0.0
        self._track_handovers: Dict[int, Dict[str, Any]] = {}
        self._frame_quality: Dict[str, Any] = {"lighting_quality": "İyi", "tamper_suspected": False}
        self._live_crowd: Dict[str, Any] = {"customers": 0, "staff": 0, "crowd_level": "Sakin"}
        self._active_motion_session: Optional[Dict[str, Any]] = None
        self._recording_person_detector = None
        self._recording_people = []
        self._recording_people_checked = None
        self._last_alarm_beep_epoch: float = 0.0
        self._last_cleanup_epoch: float = 0.0

        # Sürekli çalan hırsızlık sireni kontrolü (çalışan susturana kadar devamlı çalar)
        self._continuous_alarm_active: bool = False
        self._continuous_alarm_reason: str = ""
        self._continuous_alarm_id: Optional[str] = None
        self._continuous_alarm_started_at: Optional[str] = None
        self._continuous_alarm_stop = threading.Event()
        self._continuous_alarm_thread: Optional[threading.Thread] = None

        # Seçili kayıt klasörü yapılandırılmışsa onu kullan
        custom_dir = str(self._config.get("recording_dir") or "").strip()
        if custom_dir and not self.desktop_recording:
            try:
                cand = Path(custom_dir)
                cand.mkdir(parents=True, exist_ok=True)
                self.storage_dir = cand
            except Exception:
                pass

        # Shelf ROI tracking state (zone_id -> dict)
        self._shelf_states: Dict[str, Dict[str, Any]] = {}
        self._prev_gray_small: Any = None

    def _default_config(self) -> Dict[str, Any]:
        return {
            "enabled": False,
            "camera_model": "Tapo TC71",
            "camera_name": "Tapo TC71 Mağaza Güvenlik Kamerası",
            "host": "",
            "rtsp_port": 554,
            "username": "",
            "password": "",
            "record_stream": "/stream1",
            "analysis_stream": "/stream2",
            "record_to_pc": True,
            "recording_dir": "",
            "motion_record_duration_seconds": 180.0,
            "motion_detection_enabled": True,
            "shelf_guard_enabled": True,
            "customer_counting_enabled": True,
            "bag_tracking_enabled": True,
            "ptz_auto_update_enabled": True,
            "staff_exclusion_enabled": True,
            "auto_scene_discovery_enabled": True,
            "ask_on_no_purchase_exit": True,
            "audible_alarm_enabled": True,
            "continuous_theft_alarm_enabled": True,
            "unpaid_exit_instant_alarm": True,
            "employee_intervention_seconds": 25.0,
            "unbilled_alert_minutes": 5.0,
            "sale_match_window_seconds": 600.0,
            "staff_match_threshold": 0.80,
            "door_line_x": 0.66,
            "outside_side": "right",
            "bag_hsv_low": [0, 0, 195],
            "bag_hsv_high": [179, 58, 255],
            "shelf_depletion_threshold": 22.0,
            "motion_pixel_threshold": 18.0,
            "max_storage_days": 14,
            "shelf_zones": list(DEFAULT_SHELF_ZONES),
            "exit_zone": dict(DEFAULT_EXIT_ZONE),
            "outside_zone": dict(DEFAULT_OUTSIDE_ZONE),
            "floor_zone": dict(DEFAULT_FLOOR_ZONE),
            "updated_at": get_turkey_now_str(),
        }

    def _load_config(self) -> Dict[str, Any]:
        cfg = self._default_config()
        if self.config_path.exists():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg.update(loaded)
            except Exception as exc:
                logger.warning("Tapo kamera yapılandırması okunamadı: %s", exc)
        return cfg

    def _save_config(self) -> None:
        try:
            self.storage_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            config = dict(self._config)
            if self.desktop_recording:
                config.pop("password", None)
            tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.config_path)
        except Exception as exc:
            logger.warning("Tapo kamera yapılandırması kaydedilemedi: %s", exc)

    def _load_events(self) -> List[Dict[str, Any]]:
        if not self.events_path.exists():
            return []
        try:
            raw = json.loads(self.events_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return [x for x in raw if isinstance(x, dict)][-300:]
        except Exception:
            pass
        return []

    def _save_events(self) -> None:
        try:
            self._events = self._events[-300:]
            tmp = self.events_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._events, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.events_path)
        except Exception as exc:
            logger.debug("Tapo olay günlüğü yazma uyarısı: %s", exc)

    def get_public_config(self) -> Dict[str, Any]:
        with self._lock:
            pub = dict(self._config)
            has_pass = bool(pub.pop("password", ""))
            pub["has_password"] = has_pass
            pub["recording_dir"] = str(self.storage_dir.resolve())
            return pub

    def _apply_desktop_recording_policy(self, config):
        config.update(
            recording_dir=str(self.storage_dir), motion_record_duration_seconds=4,
            audible_alarm_enabled=False, continuous_theft_alarm_enabled=False,
            unpaid_exit_instant_alarm=False, ask_on_no_purchase_exit=False, shelf_guard_enabled=False,
            max_storage_days=min(3, int(config.get("max_storage_days") or 3)),
        )

    def update_config(self, patch: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any]]:
        if not isinstance(patch, dict):
            return False, "Geçersiz kamera ayar verisi.", self.get_public_config()

        with self._lock:
            next_cfg = dict(self._config)
            if "host" in patch:
                h = str(patch.get("host") or "").strip()
                if h and not is_valid_lan_camera_host(h):
                    return (
                        False,
                        "Güvenlik politikası: Tapo TC71 IP adresi yalnızca yerel ağ (örn. 192.168.1.50) olabilir.",
                        self.get_public_config(),
                    )
                next_cfg["host"] = h
            if "rtsp_port" in patch and patch.get("rtsp_port") is not None:
                try:
                    next_cfg["rtsp_port"] = max(1, min(65535, int(patch["rtsp_port"])))
                except (ValueError, TypeError):
                    pass
            if "username" in patch and patch.get("username") is not None:
                next_cfg["username"] = str(patch["username"]).strip()[:80]
            if "password" in patch and str(patch.get("password") or "") != "":
                next_cfg["password"] = str(patch["password"])
            if patch.get("clear_password"):
                next_cfg["password"] = ""
            for str_key in ("camera_model", "camera_name", "record_stream", "analysis_stream"):
                if str_key in patch and patch.get(str_key):
                    next_cfg[str_key] = str(patch[str_key]).strip()[:90]
            for bool_key in (
                "enabled",
                "record_to_pc",
                "motion_detection_enabled",
                "shelf_guard_enabled",
                "customer_counting_enabled",
                "bag_tracking_enabled",
                "ptz_auto_update_enabled",
                "staff_exclusion_enabled",
                "auto_scene_discovery_enabled",
                "ask_on_no_purchase_exit",
                "audible_alarm_enabled",
                "continuous_theft_alarm_enabled",
                "unpaid_exit_instant_alarm",
            ):
                if bool_key in patch:
                    next_cfg[bool_key] = bool(patch[bool_key])
            if "motion_record_duration_seconds" in patch and patch.get("motion_record_duration_seconds") is not None:
                try:
                    next_cfg["motion_record_duration_seconds"] = round(max(15.0, min(900.0, float(patch["motion_record_duration_seconds"]))), 1)
                except (ValueError, TypeError):
                    pass
            if not self.desktop_recording and "recording_dir" in patch and patch.get("recording_dir") is not None:
                rdir = str(patch.get("recording_dir") or "").strip()
                if rdir and ".." not in rdir:
                    try:
                        rp = Path(rdir)
                        rp.mkdir(parents=True, exist_ok=True)
                        next_cfg["recording_dir"] = str(rp.resolve())
                        self.storage_dir = rp
                    except Exception:
                        pass
            if "employee_intervention_seconds" in patch and patch.get("employee_intervention_seconds") is not None:
                try:
                    next_cfg["employee_intervention_seconds"] = round(max(5.0, min(300.0, float(patch["employee_intervention_seconds"]))), 1)
                except (ValueError, TypeError):
                    pass
            if "unbilled_alert_minutes" in patch and patch.get("unbilled_alert_minutes") is not None:
                try:
                    next_cfg["unbilled_alert_minutes"] = round(max(0.5, min(60.0, float(patch["unbilled_alert_minutes"]))), 2)
                except (ValueError, TypeError):
                    pass
            if "door_line_x" in patch and patch.get("door_line_x") is not None:
                try:
                    next_cfg["door_line_x"] = round(max(0.05, min(0.95, float(patch["door_line_x"]))), 4)
                    self._person_tracker.door_line_x_norm = next_cfg["door_line_x"]
                except (ValueError, TypeError):
                    pass
            if "outside_side" in patch and patch.get("outside_side") in ("left", "right"):
                next_cfg["outside_side"] = str(patch["outside_side"])
                self._person_tracker.outside_side = next_cfg["outside_side"]
            if "staff_match_threshold" in patch and patch.get("staff_match_threshold") is not None:
                try:
                    thr = round(max(0.55, min(0.98, float(patch["staff_match_threshold"]))), 3)
                    next_cfg["staff_match_threshold"] = thr
                    self._staff_bank.similarity_threshold = thr
                except (ValueError, TypeError):
                    pass
            if "sale_match_window_seconds" in patch and patch.get("sale_match_window_seconds") is not None:
                try:
                    next_cfg["sale_match_window_seconds"] = round(max(30.0, min(1800.0, float(patch["sale_match_window_seconds"]))), 1)
                except (ValueError, TypeError):
                    pass
            if "max_storage_days" in patch and patch.get("max_storage_days") is not None:
                try:
                    next_cfg["max_storage_days"] = max(1, min(120, int(patch["max_storage_days"])))
                except (ValueError, TypeError):
                    pass
            for hsv_key in ("bag_hsv_low", "bag_hsv_high"):
                if isinstance(patch.get(hsv_key), (list, tuple)) and len(patch[hsv_key]) == 3:
                    try:
                        next_cfg[hsv_key] = [max(0, min(255, int(v))) for v in patch[hsv_key]]
                    except (ValueError, TypeError):
                        pass
            if "shelf_depletion_threshold" in patch and patch.get("shelf_depletion_threshold") is not None:
                try:
                    next_cfg["shelf_depletion_threshold"] = round(max(4.0, min(80.0, float(patch["shelf_depletion_threshold"]))), 2)
                except (ValueError, TypeError):
                    pass
            if isinstance(patch.get("shelf_zones"), list) and patch["shelf_zones"]:
                cleaned_zones = []
                for idx, z in enumerate(patch["shelf_zones"][:6]):
                    if not isinstance(z, dict):
                        continue
                    cleaned_zones.append({
                        "id": str(z.get("id") or f"raf-{idx + 1}")[:40],
                        "name": str(z.get("name") or f"Raf Bölgesi {idx + 1}")[:60],
                        "x": max(0.0, min(0.95, float(z.get("x", 0.06)))),
                        "y": max(0.0, min(0.95, float(z.get("y", 0.14)))),
                        "w": max(0.05, min(1.0, float(z.get("w", 0.50)))),
                        "h": max(0.05, min(1.0, float(z.get("h", 0.65)))),
                    })
                if cleaned_zones:
                    next_cfg["shelf_zones"] = cleaned_zones
            for zone_key, def_name in (("exit_zone", "Mağaza Çıkış Kapısı"), ("outside_zone", "Kapı Dış Kısım"), ("floor_zone", "Mağaza Zemin Alanı")):
                if isinstance(patch.get(zone_key), dict):
                    ez = patch[zone_key]
                    next_cfg[zone_key] = {
                        "id": str(ez.get("id") or zone_key)[:40],
                        "name": str(ez.get("name") or def_name)[:60],
                        "x": max(0.0, min(0.95, float(ez.get("x", 0.66)))),
                        "y": max(0.0, min(0.95, float(ez.get("y", 0.08)))),
                        "w": max(0.05, min(1.0, float(ez.get("w", 0.30)))),
                        "h": max(0.05, min(1.0, float(ez.get("h", 0.82)))),
                    }

            next_cfg["updated_at"] = get_turkey_now_str()
            if self.desktop_recording:
                self._apply_desktop_recording_policy(next_cfg)
            self._config = next_cfg
            self._save_config()

        if self._config.get("enabled") and self._config.get("host"):
            self.start_worker()
        elif not self._config.get("enabled"):
            self.stop_worker()

        return True, "✅ Tapo TC71 kamera ve raf güvenlik ayarları kaydedildi.", self.get_public_config()

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            host = self._config.get("host") or ""
            worker_alive = bool(self._worker_thread and self._worker_thread.is_alive())
            pending_cnt = sum(
                1 for p in self._pending_pickups
                if p.get("status") in ("waiting_customer_exit", "waiting_receipt")
            )
            alerts_cnt = sum(
                1 for e in self._events
                if e.get("status") in ("theft_alert_sent", "unpaid_exit_alarm", "product_stolen_alarm")
            )
            daily = self._compute_daily_stats_locked()
            return {
                "ok": True,
                "camera_model": self._config.get("camera_model") or "Tapo TC71",
                "camera_name": self._config.get("camera_name") or "Tapo TC71",
                "configured": bool(host),
                "enabled": bool(self._config.get("enabled")),
                "worker_running": worker_alive,
                "connected": bool(self._connected and worker_alive),
                "last_frame_at": self._last_frame_at,
                "last_error": self._last_error,
                "recording_dir": str(self.storage_dir.resolve()),
                "pending_shelf_pickups": pending_cnt,
                "theft_alerts_count": alerts_cnt,
                "staff_profiles_count": len(self._staff_bank.list_public()),
                "customer_profiles_count": len(self._customer_bank.list_public(limit=300)),
                "active_pos_prompts_count": sum(1 for p in self._pos_prompts if not p.get("resolved")),
                "continuous_alarm_active": bool(self._continuous_alarm_active),
                "continuous_alarm_reason": self._continuous_alarm_reason,
                "continuous_alarm_id": self._continuous_alarm_id,
                "continuous_alarm_started_at": self._continuous_alarm_started_at,
                "broom_cleaning_active": bool(time.time() <= self._broom_detected_until),
                "active_cleaning_tool": self._active_cleaning_tool if time.time() <= self._broom_detected_until else None,
                "cleaning_confidence": self._cleaning_confidence if time.time() <= self._broom_detected_until else 0.0,
                "frame_quality": dict(self._frame_quality),
                "live_crowd": dict(self._live_crowd),
                "motion_record_duration_seconds": float(self._config.get("motion_record_duration_seconds") or 180.0),
                "unbilled_alert_minutes": float(self._config.get("unbilled_alert_minutes") or 5.0),
                "ptz_status": self._ptz_tracker.status(),
                "auto_layout": self._scene_detector.get_layout_summary(),
                "hardware_accel": dict(self._hw_info),
                "vision_engine": self._gpu_metrics.get("vision_engine") or "CPU Tapo Tracker",
                "gpu_active": self._gpu_analyzer is not None,
                "gpu_fps": float(self._gpu_metrics.get("gpu_fps") or 0.0),
                "receipted_customer_exits": int(self._gpu_metrics.get("receipted_customer_exits") or daily.get("matched_sales") or 0),
                "unreceipted_customer_exits": int(self._gpu_metrics.get("unreceipted_customer_exits") or 0),
                "unreceipted_exit_rate_pct": float(self._gpu_metrics.get("unreceipted_exit_rate_pct") or 0.0),
                "vision_libraries": self._gpu_metrics.get("vision_libraries") or {},
                "daily_stats": daily,
                "config": self.get_public_config(),
            }

    def _compute_daily_stats_locked(self, date_filter: Optional[str] = None) -> Dict[str, Any]:
        day_s = (str(date_filter).strip()[:10] if date_filter else get_turkey_now_str("%Y-%m-%d"))
        day_evs = [e for e in self._events if str(e.get("occurred_at") or "")[:10] == day_s]
        entries = sum(1 for e in day_evs if e.get("kind") == "customer_entry")
        exits = sum(1 for e in day_evs if e.get("kind") == "customer_exit")
        passerbys = sum(1 for e in day_evs if e.get("kind") == "passerby_detected")
        staff_seen = sum(1 for e in day_evs if e.get("kind") == "staff_seen")
        bag_exits = sum(1 for e in day_evs if e.get("kind") in ("customer_exit", "unpaid_exit_alarm") and e.get("carrying_bag"))
        matched_sales = sum(1 for e in day_evs if e.get("receipt_cut"))
        unpaid_alarms = sum(
            1 for e in day_evs
            if e.get("kind") in ("unpaid_exit_alarm", "product_stolen_alarm")
            or e.get("status") in ("theft_alert_sent", "unpaid_exit_alarm", "product_stolen_alarm")
        )
        stolen_alarms = sum(1 for e in day_evs if e.get("kind") == "product_stolen_alarm" or e.get("status") == "product_stolen_alarm")
        no_purchase_exits = sum(1 for e in day_evs if e.get("kind") == "customer_exit" and not e.get("receipt_cut"))
        shelf_pickups = sum(1 for e in day_evs if e.get("kind") == "shelf_pickup")
        return {
            "date": day_s,
            "passerby_count": passerbys,
            "customer_entries": entries,
            "customer_exits": exits,
            "no_purchase_exits": no_purchase_exits,
            "current_inside_estimate": max(0, entries - exits),
            "staff_detections": staff_seen,
            "bag_exits": bag_exits,
            "matched_sales": matched_sales,
            "shelf_pickups": shelf_pickups,
            "unpaid_alarms": unpaid_alarms,
            "stolen_alarms": stolen_alarms,
            "detected_products_count": len(self._scene_detector.detected_products),
        }

    def get_daily_stats(self, date_filter: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                **self._compute_daily_stats_locked(date_filter),
                "ptz_status": self._ptz_tracker.status(),
                "auto_layout": self._scene_detector.get_layout_summary(),
                "staff_profiles": self._staff_bank.list_public(),
                "customer_profiles": self._customer_bank.list_public(limit=40),
                "top_customers": self._customer_bank.list_top_customers(limit=15),
                "continuous_alarm_active": bool(self._continuous_alarm_active),
                "continuous_alarm_reason": self._continuous_alarm_reason,
                "broom_cleaning_active": bool(time.time() <= self._broom_detected_until),
                "active_cleaning_tool": self._active_cleaning_tool if time.time() <= self._broom_detected_until else None,
                "cleaning_confidence": self._cleaning_confidence if time.time() <= self._broom_detected_until else 0.0,
                "frame_quality": dict(self._frame_quality),
                "live_crowd": dict(self._live_crowd),
                "recording_dir": str(self.storage_dir.resolve()),
                "motion_record_duration_seconds": float(self._config.get("motion_record_duration_seconds") or 180.0),
                "hardware_accel": dict(self._hw_info),
                "vision_engine": self._gpu_metrics.get("vision_engine") or "CPU Tapo Tracker",
                "gpu_active": self._gpu_analyzer is not None,
                "gpu_fps": float(self._gpu_metrics.get("gpu_fps") or 0.0),
                "receipted_customer_exits": int(self._gpu_metrics.get("receipted_customer_exits") or 0),
                "unreceipted_customer_exits": int(self._gpu_metrics.get("unreceipted_customer_exits") or 0),
                "unreceipted_exit_rate_pct": float(self._gpu_metrics.get("unreceipted_exit_rate_pct") or 0.0),
            }

    def list_customer_profiles(self, limit: int = 80) -> List[Dict[str, Any]]:
        with self._lock:
            return self._customer_bank.list_public(limit=limit)

    def list_top_customers(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            return self._customer_bank.list_top_customers(limit=limit)

    def capture_clean_reference(self) -> Dict[str, Any]:
        """Mevcut temiz ortam görüntüsünü referans olarak kaydeder (döküntü/dağınıklık algılama için)."""
        with self._lock:
            if self._latest_frame_bgr is None:
                return {"ok": False, "message": "Henüz kamera görüntüsü yok; bağlantı kurulunca kaydedilebilir."}
            self._scene_detector.set_clean_reference(self._latest_frame_bgr)
            return {
                "ok": True,
                "message": "✨ Temiz ortam referansı kaydedildi! Artık döküntü, leke ve temizlik değişimleri buna göre ölçülecek.",
                "cleaning": self._scene_detector.get_cleaning_summary(),
            }

    # ------------------------------------------------------------------
    # SÜREKLİ HIRSIZLIK ALARMI (ÇALIŞAN DURDURANA KADAR DEVAMLI ÇALAR)
    # ------------------------------------------------------------------
    def start_continuous_alarm(self, *, reason: str, alarm_id: Optional[str] = None, max_duration_sec: float = 300.0) -> Dict[str, Any]:
        if self.desktop_recording:
            return {"ok": False, "message": "Otomatik kamera sireni kapalı."}
        with self._lock:
            self._continuous_alarm_active = True
            self._continuous_alarm_reason = str(reason or "Hırsızlık / Fişsiz Çıkış Alarmı")
            self._continuous_alarm_id = alarm_id or f"siren_{uuid.uuid4().hex[:8]}"
            self._continuous_alarm_started_at = get_turkey_now_str()
            self._continuous_alarm_stop.clear()
            already_running = bool(self._continuous_alarm_thread and self._continuous_alarm_thread.is_alive())
            audible = bool(self._config.get("audible_alarm_enabled", True))
            if not already_running and audible:
                def _siren_loop() -> None:
                    end_ep = time.time() + float(max_duration_sec)
                    while not self._continuous_alarm_stop.is_set() and time.time() < end_ep:
                        trigger_bip_bip_alarm(repeat=3, freq_hz=2150, duration_ms=190, pause_ms=90)
                        if self._continuous_alarm_stop.wait(2.2):
                            break
                    with self._lock:
                        if time.time() >= end_ep:
                            self._continuous_alarm_active = False

                self._continuous_alarm_thread = threading.Thread(
                    target=_siren_loop,
                    name="TapoContinuousTheftSiren",
                    daemon=True,
                )
                self._continuous_alarm_thread.start()
            return {
                "ok": True,
                "active": self._continuous_alarm_active,
                "alarm_id": self._continuous_alarm_id,
                "reason": self._continuous_alarm_reason,
            }

    def stop_continuous_alarm(self, *, resolved_by: str = "Çalışan") -> Dict[str, Any]:
        with self._lock:
            was_active = self._continuous_alarm_active
            self._continuous_alarm_active = False
            self._continuous_alarm_stop.set()
            self._continuous_alarm_reason = ""
            self._continuous_alarm_id = None
            # Aktif alarm/uyarı kartlarını da kapat ki kullanıcı tek tıkla tamamen susturabilsin
            now_s = get_turkey_now_str()
            for p in self._pos_prompts:
                if not p.get("resolved") and p.get("kind") in ("theft_alarm_banner", "exit_intervention_prompt", "pos_cashier_warning"):
                    p["resolved"] = True
                    p["resolved_at"] = now_s
                    p["decision"] = f"alarm_stopped:{resolved_by}"
            for iv in self._pending_interventions:
                if iv.get("status") == "waiting_employee":
                    iv["status"] = "stopped_by_employee"
            return {
                "ok": True,
                "was_active": was_active,
                "message": f"🔇 Alarm {resolved_by} tarafından susturuldu." if was_active else "🔇 Tüm aktif uyarılar ve alarm susturuldu.",
            }

    def capture_staff_sample_from_live(
        self,
        *,
        name: str,
        role: str = "personel",
        staff_id: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Kamera önündeki aktif kişiyi (veya merkez kişi kadrajını) yakalayıp çalışan hafızasına kaydeder."""
        import cv2
        import numpy as np
        clean_name = str(name or "").strip()[:60]
        if not clean_name:
            return False, "Lütfen çalışan adını giriniz.", None
        with self._lock:
            src = self._latest_full_frame_bgr if self._latest_full_frame_bgr is not None else self._latest_frame_bgr
            frame = src.copy() if src is not None else None
            best_tr = None
            best_area = 0
            for tr in self._person_tracker.tracks.values():
                bx, by, bw, bh = tr.box
                area = bw * bh
                if area > best_area:
                    best_area = area
                    best_tr = tr

        # Eğer arka plan işçisi henüz kare almadıysa anında RTSP'den (/stream2 -> /stream1) kare çek!
        if frame is None:
            ok_snap, snap_msg, jpg_bytes = self.test_connection_and_snapshot()
            if ok_snap and jpg_bytes:
                arr = np.frombuffer(jpg_bytes, dtype=np.uint8)
                frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if frame is not None:
                    with self._lock:
                        self._latest_full_frame_bgr = frame.copy()
                        self._latest_frame_bgr = cv2.resize(frame, (320, 180))
            else:
                return False, f"Canlı kamera görüntüsü alınamadı: {snap_msg}", None

        if frame is None:
            return False, "Kamera karesi çözümlenemedi; bağlantıyı kontrol edin.", None

        fh, fw = frame.shape[:2]
        if best_tr is not None:
            sx, sy = fw / 320.0, fh / 180.0
            px, py, pw, ph = best_tr.box
            x1 = max(0, int(px * sx))
            y1 = max(0, int(py * sy))
            x2 = min(fw, int((px + pw) * sx))
            y2 = min(fh, int((py + ph) * sy))
            crop = frame[y1:y2, x1:x2] if (x2 > x1 + 16 and y2 > y1 + 24) else frame
        else:
            x1, x2 = int(fw * 0.22), int(fw * 0.78)
            y1, y2 = int(fh * 0.08), int(fh * 0.94)
            crop = frame[y1:y2, x1:x2]

        ok, msg, prof = self.enroll_staff_from_bgr(name=clean_name, crop_bgr=crop, role=role, staff_id=staff_id)
        if ok and best_tr is not None and prof is not None:
            with self._lock:
                best_tr.is_staff = True
                best_tr.staff_id = prof["id"]
                best_tr.staff_name = prof["name"]
                self._events = [
                    e for e in self._events
                    if not (e.get("kind") == "customer_entry" and e.get("track_id") == best_tr.track_id)
                ]
                self._save_events()
        return ok, msg, prof

    # ------------------------------------------------------------------
    # YÜKSEK ÇÖZÜNÜRLÜKLÜ KANIT EKRAN GÖRÜNTÜSÜ (SS) & KİŞİ KIRPINTISI
    # ------------------------------------------------------------------
    def capture_evidence_screenshots(
        self,
        *,
        label: str,
        customer_label: str = "Ziyaretçi",
        shelf_name: str = "Mağaza",
        person_box: Optional[Tuple[int, int, int, int]] = None,
        dt_str: Optional[str] = None,
    ) -> Dict[str, Optional[str]]:
        """Tam kare üzerine kırmızı kanıt şeridi/tarih/müşteri bilgisi basılmış HD SS + kişi yakın çekim kırpıntısı kaydeder."""
        import cv2
        now_s = dt_str or get_turkey_now_str()
        with self._lock:
            src = self._latest_full_frame_bgr if self._latest_full_frame_bgr is not None else self._latest_frame_bgr
            if src is None:
                return {"annotated_rel": None, "person_crop_rel": None}
            frame = src.copy()

        fh, fw = frame.shape[:2]
        annotated = frame.copy()
        # Üst kırmızı kanıt şeridi
        bar_h = max(28, int(fh * 0.11))
        cv2.rectangle(annotated, (0, 0), (fw, bar_h), (24, 24, 210), -1)
        banner_txt = f"KANIT SS | {now_s} | {customer_label} | {shelf_name} | {label}"
        cv2.putText(
            annotated,
            banner_txt[:95],
            (8, int(bar_h * 0.68)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.46 if fw < 500 else 0.56,
            (255, 255, 255),
            1,
            cv2.LINE_AA,
        )

        crop_rel = None
        if person_box is not None:
            # person_box 320x180 analiz boyutundaysa tam kareye ölçekle
            sx = fw / 320.0
            sy = fh / 180.0
            px, py, pw, ph = person_box
            x1 = max(0, int(px * sx))
            y1 = max(0, int(py * sy))
            x2 = min(fw, int((px + pw) * sx))
            y2 = min(fh, int((py + ph) * sy))
            if x2 > x1 + 10 and y2 > y1 + 10:
                cv2.rectangle(annotated, (x1, y1), (x2, y2), (0, 0, 255), 2)
                crop = frame[y1:y2, x1:x2]
                ok_c, buf_c = cv2.imencode(".jpg", crop, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
                if ok_c:
                    crop_rel = self._save_snapshot_bytes(buf_c.tobytes(), "kanit_kisi", now_s)

        ann_rel = None
        ok_a, buf_a = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        if ok_a:
            ann_rel = self._save_snapshot_bytes(buf_a.tobytes(), "kanit_ss", now_s)

        return {"annotated_rel": ann_rel, "person_crop_rel": crop_rel}

    def discover_scene_now(self) -> Dict[str, Any]:
        with self._lock:
            if self._latest_frame_bgr is None:
                return {"ok": False, "message": "Henüz kamera görüntüsü alınmadı; kamera bağlandığında otomatik keşfedilecek."}
            layout = self._scene_detector.discover_layout(self._latest_frame_bgr, now_epoch=time.time(), force=True)
            if layout.get("door_zone"):
                self._person_tracker.door_line_x_norm = float(layout["door_zone"].get("door_line_x", 0.66))
                self._person_tracker.outside_side = str(layout["door_zone"].get("outside_side", "right"))
            return {"ok": True, "message": "✅ Kapı, zemin, masa, raf reyonları ve ürünler otomatik tespit edildi.", "layout": layout}

    # ------------------------------------------------------------------
    # POS EKRANI CANLI SORU & UYARI KUYRUĞU ("Bir şey almadan çıktı, doğru mu?", Kasiyer Uyarıları)
    # ------------------------------------------------------------------
    def _push_pos_prompt_locked(self, prompt: Dict[str, Any]) -> Dict[str, Any]:
        self._pos_prompts.append(prompt)
        self._pos_prompts = self._pos_prompts[-80:]
        return prompt

    def get_pos_prompts(self, *, include_resolved: bool = False, now_epoch: Optional[float] = None) -> List[Dict[str, Any]]:
        self.evaluate_pending_pickups(now_epoch=now_epoch)
        with self._lock:
            items = [
                dict(p) for p in self._pos_prompts
                if include_resolved or not p.get("resolved")
            ]
            items.sort(key=lambda x: float(x.get("epoch") or 0.0), reverse=True)
            return items[:25]

    def resolve_pos_prompt(
        self,
        *,
        prompt_id: str,
        decision: str,
        note: str = "",
        now_epoch: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Kasiyerin POS ekranındaki soruya veya müdahale uyarısına verdiği yanıtı işler.
        decision:
          - 'confirmed_no_purchase': Evet, müşteri bir şey almadan çıktı (normal)
          - 'employee_stopped_ok': Çalışan kontrol etti / durdurdu, sorun yok
          - 'will_enter_sale': Şimdi satış fişi girilecek
          - 'report_theft': Ürün aldı / durdurulamadı -> Hırsızlık (BİP BİP BİP) alarmı üret!
          - 'dismiss': Bilgi mesajını kapat
        """
        ts = float(now_epoch if now_epoch is not None else time.time())
        target: Optional[Dict[str, Any]] = None
        with self._lock:
            for p in self._pos_prompts:
                if p.get("id") == prompt_id:
                    target = p
                    break
            if target is None:
                return {"ok": False, "message": "POS bildirimi bulunamadı."}

            target["resolved"] = True
            target["resolved_at"] = get_turkey_now_str()
            target["decision"] = decision
            target["note"] = str(note or "")[:160]

            # İlgili bekleyen çalışan müdahalesi varsa iptal et / kapat
            int_id = target.get("intervention_id")
            if int_id:
                for iv in self._pending_interventions:
                    if iv.get("id") == int_id and iv.get("status") == "waiting_employee":
                        iv["status"] = "stopped_by_employee" if decision != "report_theft" else "escalated_theft"

            prof_id = target.get("customer_profile_id")
            if decision == "confirmed_no_purchase":
                self._customer_bank.record_incident(prof_id, "no_purchase_exit")
                return {"ok": True, "message": "✅ Müşterinin bir şey almadan çıktığı doğrulandı ve profile işlendi.", "prompt": dict(target)}

            if decision in ("employee_stopped_ok", "dismiss"):
                self.stop_continuous_alarm(resolved_by="Çalışan")
                return {"ok": True, "message": "✅ Çalışan kontrolü kaydedildi ve alarm durduruldu.", "prompt": dict(target)}

            if decision == "will_enter_sale":
                self.stop_continuous_alarm(resolved_by="Fiş Girişi")
                return {"ok": True, "message": "🧾 Fiş kesimi bekleniyor; satış tamamlandığında otomatik eşleşecek.", "prompt": dict(target)}

        if decision == "report_theft":
            al = self.trigger_product_stolen_alarm(
                confirmed_by_staff=True,
                reason=f"Kasiyer / çalışan hırsızlık bildirdi ({target.get('customer_label') or 'Müşteri'})",
                shelf_name=str(target.get("shelf_name") or "Mağaza Rafı"),
                customer_profile_id=target.get("customer_profile_id"),
                customer_label=target.get("customer_label"),
                snapshot_rel=target.get("snapshot_rel"),
                now_epoch=ts,
            )
            return {"ok": True, "message": "🚨 Hırsızlık olayı kaydedildi ve BİP BİP BİP alarmı tetiklendi!", "alarm": al, "prompt": dict(target)}

        return {"ok": True, "prompt": dict(target)}

    # ------------------------------------------------------------------
    # ÇALIŞAN ÖĞRENME / YÖNETİMİ
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # ÇALIŞAN / MİSAFİR / MÜŞTERİ YÜZ KASASI (OTOMATİK GELİŞEN KÜTÜPHANE)
    # ------------------------------------------------------------------
    def _get_face_vault(self) -> Any:
        if self._face_vault is not None:
            return self._face_vault
        try:
            from app.vision.face_recognition import CustomerFaceVault
            self._face_vault = CustomerFaceVault(
                storage_dir=self.storage_dir,
                require_explicit_consent=False,
                similarity_threshold=0.40,
                max_poses_per_customer=12,
                auto_enrich_enabled=True,
                auto_enrich_min_sim=0.60,
                auto_enrich_max_dup_sim=0.92,
                auto_enrich_cooldown_sec=60.0,
            )
        except Exception as exc:
            logger.debug("Yüz kasası başlatılamadı: %s", exc)
            return None
        return self._face_vault

    def _get_face_engine(self) -> Any:
        if self._face_engine is not None:
            return self._face_engine
        if self._face_init_attempted:
            return None
        self._face_init_attempted = True
        vault = self._get_face_vault()
        if vault is None:
            return None
        try:
            from app.vision.face_recognition import (
                FaceRecognitionEngine,
                SFACE_MODEL_NAME,
                YUNET_MODEL_NAME,
            )
            from app.vision.people_tracker import DEFAULT_MODELS_DIR

            yunet_p = Path(DEFAULT_MODELS_DIR) / YUNET_MODEL_NAME
            sface_p = Path(DEFAULT_MODELS_DIR) / SFACE_MODEL_NAME
            if not (yunet_p.is_file() and sface_p.is_file()):
                return None
            self._face_engine = FaceRecognitionEngine(vault=vault, models_dir=DEFAULT_MODELS_DIR)
        except Exception as exc:
            logger.debug("YuNet+SFace yüz tanıma motoru başlatılamadı: %s", exc)
            return None
        return self._face_engine

    def _get_gpu_analyzer(self) -> Any:
        if self._gpu_analyzer is not None:
            return self._gpu_analyzer
        if self._gpu_init_attempted:
            return None
        self._gpu_init_attempted = True
        if os.getenv("DISABLE_GPU_VISION", "").strip().lower() in ("1", "true", "yes"):
            return None
        import sys as _sys
        if ("unittest" in _sys.modules) or ("pytest" in _sys.modules):
            return None
        try:
            from app.vision.live_gpu_analyzer import LiveGpuAnalyzer, is_gpu_vision_available
            if not is_gpu_vision_available():
                return None
            vault = self._get_face_vault()
            self._gpu_analyzer = LiveGpuAnalyzer(
                face_vault=vault,
                match_window_sec=float(self._config.get("sale_match_window_seconds") or 300.0),
                camera_id=str(self._config.get("camera_model") or "cam_main"),
            )
            logger.info("GPU canlı analiz motoru aktif edildi: %s", self._gpu_analyzer.people_model_name)
        except Exception as exc:
            logger.debug("GPU canlı analiz motoru başlatılamadı (CPU yedek devrede): %s", exc)
            return None
        return self._gpu_analyzer

    def list_staff(self) -> List[Dict[str, Any]]:
        with self._lock:
            merged: Dict[str, Dict[str, Any]] = {}
            for p in self._staff_bank.list_public():
                pid = str(p.get("id") or "")
                merged[pid] = {
                    **p,
                    "profile_type": p.get("profile_type") or "staff",
                    "body_poses_stored": int(p.get("poses_stored") or 0),
                    "face_enrolled": False,
                    "face_poses_stored": 0,
                    "auto_enriched_count": 0,
                }
            vault = self._get_face_vault()
            if vault is not None:
                for fp in vault.list_profiles():
                    pid = str(fp.get("customer_id") or "")
                    if not pid:
                        continue
                    existing = merged.get(pid)
                    if existing is None:
                        # İsim bazlı birleştirme (örn. web kamerasından kaydedilip sonradan Tapo'dan vücut açısı eklenmişse)
                        fname_l = str(fp.get("display_name") or "").strip().lower()
                        for m_item in merged.values():
                            if str(m_item.get("name") or "").strip().lower() == fname_l:
                                existing = m_item
                                break
                    if existing is not None:
                        existing["face_enrolled"] = True
                        existing["face_poses_stored"] = int(fp.get("poses_stored") or 0)
                        existing["auto_enriched_count"] = int(fp.get("auto_enriched_count") or 0)
                        existing["profile_type"] = fp.get("profile_type") or existing.get("profile_type") or "staff"
                        existing["poses_stored"] = max(int(existing.get("body_poses_stored") or 0), int(fp.get("poses_stored") or 0))
                        existing["samples"] = max(int(existing.get("samples") or 0), int(fp.get("poses_stored") or 0))
                        if not existing.get("photo_rel") and fp.get("photo_rel"):
                            existing["photo_rel"] = fp.get("photo_rel")
                        existing["face_id"] = pid
                    else:
                        merged[pid] = {
                            "id": pid,
                            "face_id": pid,
                            "name": fp.get("display_name") or pid,
                            "role": fp.get("role") or "personel",
                            "profile_type": fp.get("profile_type") or "staff",
                            "samples": int(fp.get("poses_stored") or 0),
                            "poses_stored": int(fp.get("poses_stored") or 0),
                            "body_poses_stored": 0,
                            "face_enrolled": True,
                            "face_poses_stored": int(fp.get("poses_stored") or 0),
                            "auto_enriched_count": int(fp.get("auto_enriched_count") or 0),
                            "photo_rel": fp.get("photo_rel"),
                            "created_at": fp.get("updated_at") or "",
                            "last_seen_at": fp.get("updated_at") or "",
                        }
            return list(merged.values())

    def enroll_person_face_from_jpeg(
        self,
        *,
        name: str,
        jpeg_bytes: bytes,
        profile_type: str = "staff",
        role: str = "personel",
        staff_id: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """PC web kamerası veya fotoğraftan yüksek çözünürlüklü 128-D yüz vektörü kaydeder."""
        import cv2
        import numpy as np

        clean_name = str(name or "").strip()[:60]
        if not clean_name:
            return False, "İsim gerekli.", None

        face_engine = self._get_face_engine()
        if face_engine is None:
            return False, "Yüz tanıma motoru (YuNet/SFace) bu ortamda hazır değil; Tapo vücut kaydı veya E:\\GallusVision venv kullanın.", None

        arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None:
            return False, "Geçersiz görsel verisi.", None

        raw_type = str(profile_type or "staff").strip().lower()
        p_type = raw_type if raw_type in ("staff", "guest", "customer") else "staff"
        sid = str(staff_id or "").strip()
        if not sid:
            # Aynı isim ve türde mevcut yüz profili varsa otomatik birleştir
            for existing in face_engine.vault.list_profiles():
                if (
                    str(existing.get("display_name") or "").strip().lower() == clean_name.lower()
                    and existing.get("profile_type") == p_type
                ):
                    sid = str(existing["customer_id"])
                    break
        if not sid:
            sid = f"{p_type}_{uuid.uuid4().hex[:8]}"

        photo_rel = None
        try:
            thumbs_dir = self.storage_dir / "staff_thumbs"
            thumbs_dir.mkdir(parents=True, exist_ok=True)
            ok_e, buf_e = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
            if ok_e:
                fname = f"face_{sid}.jpg"
                (thumbs_dir / fname).write_bytes(buf_e.tobytes())
                photo_rel = f"staff_thumbs/{fname}"
        except Exception:
            pass

        res = face_engine.enroll_from_frame(
            frame,
            customer_id=sid,
            display_name=clean_name,
            profile_type=p_type,
            role=role,
            consent_given=False,
            recorded_by="Webcam",
            photo_rel=photo_rel,
        )
        if not res.get("ok"):
            return False, str(res.get("message") or "Karede net yüz algılanamadı."), None

        type_tr = {"staff": "Çalışan/Sahip", "guest": "Sohbet Misafiri", "customer": "Kayıtlı Müşteri"}.get(p_type, "Profil")
        prof = {
            "id": sid,
            "face_id": sid,
            "name": clean_name,
            "role": res.get("role") or role,
            "profile_type": p_type,
            "face_enrolled": True,
            "face_poses_stored": int(res.get("poses_stored") or 1),
            "poses_stored": int(res.get("poses_stored") or 1),
            "photo_rel": res.get("photo_rel") or photo_rel,
        }
        return True, f"✅ '{clean_name}' ({type_tr}) yüz hafızasına kaydedildi ({prof['face_poses_stored']} açı).", prof

    def enroll_staff_face_from_jpeg(
        self,
        *,
        name: str,
        jpeg_bytes: bytes,
        role: str = "personel",
        staff_id: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        return self.enroll_person_face_from_jpeg(
            name=name,
            jpeg_bytes=jpeg_bytes,
            profile_type="staff",
            role=role,
            staff_id=staff_id,
        )

    def _match_faces_on_tracks(self, full_frame: Any, tracker_res: Dict[str, Any], ts: float, now_str: str) -> None:
        """Aktif kişi izlerini şifreli yüz kasasıyla karşılaştırıp yüksek güvenli eşleşmelerde kütüphaneyi otomatik geliştirir."""
        active_tracks = tracker_res.get("active_tracks") or []
        if not active_tracks or (ts - self._last_face_check_epoch) < 1.2:
            return
        vault = self._get_face_vault()
        if vault is None or not vault.list_profiles():
            return
        face_engine = self._get_face_engine()
        if face_engine is None:
            return
        self._last_face_check_epoch = ts

        fh, fw = full_frame.shape[:2]
        sx, sy = fw / 320.0, fh / 180.0
        for tr in active_tracks:
            if getattr(tr, "is_staff", False) and tr.track_id in self._face_matched_tracks:
                continue
            bx, by, bw, bh = tr.box
            x1 = max(0, int(bx * sx))
            y1 = max(0, int(by * sy))
            x2 = min(fw, int((bx + bw) * sx))
            y2 = min(fh, int((by + bh) * sy))
            # Yüz çoğunlukla üst %60 kısımdadır
            y_face_end = min(y2, y1 + max(28, int((y2 - y1) * 0.65)))
            if (x2 - x1) < 28 or (y_face_end - y1) < 28:
                continue
            crop = full_frame[y1:y_face_end, x1:x2]
            try:
                res = face_engine.identify_frame(crop)
            except Exception:
                continue
            matches = res.get("matches") or []
            if not matches:
                continue
            hit = max(matches, key=lambda m: float(m.get("similarity") or 0.0))
            p_type = str(hit.get("profile_type") or "customer")
            cid = str(hit.get("customer_id") or "")
            dname = str(hit.get("display_name") or cid)
            sim = float(hit.get("similarity") or 0.0)
            self._face_matched_tracks[tr.track_id] = hit

            if p_type == "staff":
                was_staff = bool(getattr(tr, "is_staff", False))
                tr.is_staff = True
                tr.staff_id = cid
                tr.staff_name = dname
                tr.staff_score = sim
                if not was_staff:
                    tracker_res.setdefault("newly_identified_staff", []).append(tr)
                    tracker_res.setdefault("staff_seen", []).append(tr)
                    tracker_res["new_entries"] = [
                        e for e in (tracker_res.get("new_entries") or []) if e.track_id != tr.track_id
                    ]
                # Yüksek güvenli yüz eşleşmesinde Tapo vücut/kıyafet imzasını otomatik geliştir
                if sim >= 0.56 and (ts - self._last_body_enrich_epoch.get(cid, 0.0)) >= 90.0:
                    full_crop = full_frame[y1:y2, x1:x2]
                    if full_crop.size > 0:
                        self._staff_bank.enroll(
                            name=dname,
                            crop_bgr=full_crop,
                            role=str(hit.get("role") or "personel"),
                            timestamp=now_str,
                        )
                        self._last_body_enrich_epoch[cid] = ts
            elif p_type == "guest":
                tr.customer_profile_id = cid
                tr.customer_label = f"{dname} (Misafir)"
                setattr(tr, "is_regular_guest", True)
            else:
                tr.customer_profile_id = cid
                tr.customer_label = dname

        # Artık aktif olmayan iz önbelleğini temizle
        alive_ids = {t.track_id for t in active_tracks}
        for tid in list(self._face_matched_tracks.keys()):
            if tid not in alive_ids:
                self._face_matched_tracks.pop(tid, None)

    def enroll_staff_from_bgr(
        self,
        *,
        name: str,
        crop_bgr: Any,
        role: str = "personel",
        staff_id: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        import cv2
        with self._lock:
            photo_rel = None
            try:
                if crop_bgr is not None and getattr(crop_bgr, "size", 0) > 0:
                    ok_e, buf_e = cv2.imencode(".jpg", crop_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
                    if ok_e:
                        thumbs_dir = self.storage_dir / "staff_thumbs"
                        thumbs_dir.mkdir(parents=True, exist_ok=True)
                        fname = f"staff_{uuid.uuid4().hex[:8]}.jpg"
                        (thumbs_dir / fname).write_bytes(buf_e.tobytes())
                        photo_rel = f"staff_thumbs/{fname}"
            except Exception:
                pass
            prof = self._staff_bank.enroll(
                name=name,
                crop_bgr=crop_bgr,
                role=role,
                timestamp=get_turkey_now_str(),
                staff_id=staff_id,
                photo_rel=photo_rel,
            )
            if not prof:
                return False, "Çalışan görüntüsünden yeterli özellik çıkarılamadı.", None
            return True, f"✅ '{prof['name']}' çalışan profili hafızaya kaydedildi ({prof['samples']} örnek, {prof.get('poses_stored', 1)} açı).", prof

    def _save_person_portrait(self, box: Tuple[int, int, int, int], folder_name: str, file_prefix: str) -> Optional[str]:
        """Kişinin bounding box'ından net portre görseli kırpıp yerel klasöre kaydeder."""
        import cv2
        with self._lock:
            src = self._latest_full_frame_bgr if self._latest_full_frame_bgr is not None else self._latest_frame_bgr
            if src is None:
                return None
            frame = src.copy()
        fh, fw = frame.shape[:2]
        sx = fw / 320.0
        sy = fh / 180.0
        px, py, pw, ph = box
        pad_x = int(pw * 0.12)
        pad_y = int(ph * 0.10)
        x1 = max(0, int((px - pad_x) * sx))
        y1 = max(0, int((py - pad_y) * sy))
        x2 = min(fw, int((px + pw + pad_x) * sx))
        y2 = min(fh, int((py + ph + pad_y) * sy))
        if x2 <= x1 + 10 or y2 <= y1 + 10:
            return None
        crop = frame[y1:y2, x1:x2]
        ok, buf = cv2.imencode(".jpg", crop, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
        if not ok:
            return None
        try:
            out_dir = self.storage_dir / folder_name
            out_dir.mkdir(parents=True, exist_ok=True)
            fname = f"{file_prefix}.jpg"
            (out_dir / fname).write_bytes(buf.tobytes())
            return f"{folder_name}/{fname}"
        except Exception:
            return None

    def _save_instant_incident_clip(self, prefix: str = "olay_klip", dt_str: Optional[str] = None) -> Optional[str]:
        """Alarm anında son ~10 saniyelik karelerden anında oynatılabilir (kapalı) MP4 olay klibi üretir."""
        if self.desktop_recording:
            return None
        import cv2
        with self._lock:
            frames = list(self._recent_frames_ring)
        if len(frames) < 2:
            return None
        now_s = dt_str or get_turkey_now_str()
        hhmmss = now_s.replace("T", " ").split(" ")[1].replace(":", "")[:6] if " " in now_s.replace("T", " ") else "000000"
        folder = self._day_folder(now_s)
        fname_base = f"{prefix}_{hhmmss}_{uuid.uuid4().hex[:6]}"
        fh, fw = frames[0].shape[:2]
        writer = None
        chosen_name = None
        fpath = None
        try:
            # Tarayıcı / Electron <video> tam uyumluluğu için önce WebM (VP80) dene, olmazsa MP4 (mp4v)
            for ext, codec in ((".webm", "VP80"), (".mp4", "mp4v")):
                cand_name = fname_base + ext
                cand_path = folder / cand_name
                fourcc = cv2.VideoWriter_fourcc(*codec)
                w_try = cv2.VideoWriter(str(cand_path), fourcc, 5.0, (fw, fh))
                if w_try and w_try.isOpened():
                    writer = w_try
                    chosen_name = cand_name
                    fpath = cand_path
                    break
                if w_try:
                    w_try.release()
            if writer is None or fpath is None or chosen_name is None:
                return None
            for fr in frames:
                if fr.shape[:2] != (fh, fw):
                    fr = cv2.resize(fr, (fw, fh))
                writer.write(fr)
            writer.release()
            writer = None
            if fpath.is_file() and fpath.stat().st_size > 200:
                return f"{folder.name}/{chosen_name}"
        except Exception:
            pass
        finally:
            if writer is not None:
                try:
                    writer.release()
                except Exception:
                    pass
        return None

    def enroll_staff_from_track(
        self,
        *,
        name: str,
        track_id: int,
        role: str = "personel",
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        with self._lock:
            tr = self._person_tracker.get_track(int(track_id))
            if tr is None or tr.embedding is None:
                return False, "Belirtilen kişi izi (track) aktif değil.", None
            photo_rel = self._save_person_portrait(tr.box, "staff_thumbs", f"staff_{uuid.uuid4().hex[:8]}")
            prof = self._staff_bank.enroll(
                name=name,
                embedding=tr.embedding,
                role=role,
                timestamp=get_turkey_now_str(),
                photo_rel=photo_rel,
            )
            if not prof:
                return False, "Çalışan profili kaydedilemedi.", None
            tr.is_staff = True
            tr.staff_id = prof["id"]
            tr.staff_name = prof["name"]
            # Bu iz daha önce yanlışlıkla müşteri girişi sayıldıysa geri al
            self._events = [
                e for e in self._events
                if not (e.get("kind") == "customer_entry" and e.get("track_id") == tr.track_id)
            ]
            self._save_events()
            return True, f"✅ Track #{track_id} '{prof['name']}' olarak görseliyle hafızaya kaydedildi ve müşteri sayımından çıkarıldı.", prof

    def enroll_staff_from_jpeg(
        self,
        *,
        name: str,
        jpeg_bytes: bytes,
        role: str = "personel",
        staff_id: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        import cv2
        import numpy as np
        arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return False, "Geçersiz JPEG görseli.", None
        return self.enroll_staff_from_bgr(name=name, crop_bgr=img, role=role, staff_id=staff_id)

    def delete_staff(self, staff_id: str) -> bool:
        with self._lock:
            target_name = None
            for p in self._staff_bank.list_public():
                if p.get("id") == staff_id:
                    target_name = p.get("name")
                    break
            deleted_body = self._staff_bank.delete(staff_id)
            deleted_face = False
            vault = self._get_face_vault()
            if vault is not None:
                deleted_face = bool(vault.revoke_and_delete(staff_id))
                if not deleted_face and target_name:
                    for fp in vault.list_profiles():
                        if str(fp.get("display_name") or "").lower() == str(target_name).lower():
                            deleted_face = bool(vault.revoke_and_delete(fp["customer_id"])) or deleted_face
            return bool(deleted_body or deleted_face)

    def recalibrate_ptz(self) -> Dict[str, Any]:
        """Oynar başlıklı kamera yeni konuma getirildiğinde referans kareyi hemen günceller."""
        import cv2
        with self._lock:
            if self._latest_frame_bgr is not None:
                small = cv2.resize(self._latest_frame_bgr, (320, 180))
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                gray_blur = cv2.GaussianBlur(gray, (5, 5), 0)
                self._ptz_tracker.reset_reference(gray_blur)
                self._init_shelf_baselines(gray_blur, self._latest_jpeg)
                self._prev_gray_small = gray_blur
                return {"ok": True, "message": "✅ Kamera referans açısı ve tüm bölgeler güncellendi.", "ptz_status": self._ptz_tracker.status()}
            return {"ok": False, "message": "Henüz canlı görüntü karesi yok; bağlantı kurulunca otomatik kalibre edilecek."}

    def record_system_opened(self, *, opened_at: Optional[str] = None, device_name: str = "Mağaza PC") -> Dict[str, Any]:
        """Çalışan PC'yi veya uygulamayı açtığında kayıt altına alır ve patrona bildirim yayar."""
        occ_str = opened_at or get_turkey_now_str()
        hhmm = occ_str.split(" ")[1][:5] if " " in occ_str else occ_str
        ev = {
            "id": f"sys_open_{uuid.uuid4().hex[:10]}",
            "event_uuid": str(uuid.uuid4()),
            "kind": "system_started",
            "camera_model": self._config.get("camera_model") or "Tapo TC71",
            "device_name": str(device_name or "Mağaza PC")[:80],
            "occurred_at": occ_str,
            "epoch": time.time(),
            "status": "system_opened",
            "summary": f"🟢 Sistem / Uygulama Açıldı — {device_name} saat {hhmm} itibarıyla çalışıyor.",
        }
        with self._lock:
            self._events.append(ev)
            self._save_events()
        if callable(self.on_theft_alert):
            try:
                self.on_theft_alert(ev)
            except Exception as exc:
                logger.debug("Sistem açılış bildirimi callback uyarısı: %s", exc)
        return ev

    def _load_continuous_index(self) -> List[Dict[str, Any]]:
        if not self._continuous_index_path.is_file():
            return []
        try:
            raw_txt = json.loads(self._continuous_index_path.read_text(encoding="utf-8"))
            return raw_txt if isinstance(raw_txt, list) else []
        except Exception:
            return []

    def _save_continuous_index_locked(self) -> None:
        try:
            self.storage_dir.mkdir(parents=True, exist_ok=True)
            data = self._continuous_segments[-500:]
            tmp = self._continuous_index_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._continuous_index_path)
        except Exception as exc:
            logger.debug("Sürekli kayıt indeksi kaydedilemedi: %s", exc)

    def _record_segment_minute(
        self,
        now_epoch: float,
        timestamp_str: str,
        *,
        motion_score: float = 0.0,
        event_tag: Optional[str] = None,
    ) -> None:
        with self._lock:
            seg = self._active_segment
            if not seg:
                return
            hhmm = str(timestamp_str or "")[11:16] or get_turkey_now_str("%H:%M")
            mins = seg.setdefault("minutes", {})
            entry = mins.get(hhmm)
            offset_sec = max(0, int(now_epoch - float(seg.get("start_epoch") or now_epoch)))
            if entry is None:
                entry = {
                    "minute": hhmm,
                    "offset_sec": offset_sec,
                    "motion_peak": round(float(motion_score or 0.0), 4),
                    "events": [],
                }
                mins[hhmm] = entry
            else:
                entry["motion_peak"] = round(max(float(entry.get("motion_peak") or 0.0), float(motion_score or 0.0)), 4)
            if event_tag and event_tag not in entry["events"]:
                entry["events"].append(event_tag)
            seg["end_epoch"] = now_epoch
            seg["ended_at"] = timestamp_str
            if (now_epoch - self._last_index_flush_epoch) >= 30.0:
                self._last_index_flush_epoch = now_epoch
                self._save_continuous_index_locked()

    def _current_clip_ref(self, now_epoch: Optional[float] = None) -> Tuple[Optional[str], int]:
        ts = float(now_epoch if now_epoch is not None else time.time())
        seg = self._active_segment
        if seg and seg.get("clip_rel"):
            return str(seg["clip_rel"]), max(0, int(ts - float(seg.get("start_epoch") or ts)))
        sess_clip = (self._active_motion_session or {}).get("clip_rel")
        return (str(sess_clip), 0) if sess_clip else (None, 0)

    def rename_staff(self, staff_id: str, new_name: str) -> Dict[str, Any]:
        clean = str(new_name or "").strip()[:60]
        if not staff_id or not clean:
            return {"ok": False, "message": "Çalışan ID ve yeni isim zorunludur."}
        with self._lock:
            res = self._staff_bank.rename(staff_id, clean)
            if not res:
                return {"ok": False, "message": "Çalışan bulunamadı."}
            return {"ok": True, "message": f"✅ Çalışan adı '{clean}' olarak güncellendi.", "staff": res}

    def get_activity_timeline(self, *, date_filter: Optional[str] = None, kind: str = "all") -> Dict[str, Any]:
        day_s = (str(date_filter).strip()[:10] if date_filter else get_turkey_now_str("%Y-%m-%d"))
        allowed = {"customer_entry", "customer_exit", "bag_handover", "shelf_pickup", "unpaid_exit_alarm", "product_stolen_alarm"}
        kind_l = str(kind or "all").strip().lower()
        with self._lock:
            available_dates = sorted({str(e.get("occurred_at") or "")[:10] for e in self._events if len(str(e.get("occurred_at") or "")) >= 10}, reverse=True)
            if day_s not in available_dates:
                available_dates.insert(0, day_s)
            day_evs = [
                dict(e) for e in self._events
                if str(e.get("occurred_at") or "")[:10] == day_s and e.get("kind") in allowed
            ]
        summary = {
            "entries": sum(1 for e in day_evs if e.get("kind") == "customer_entry"),
            "exits": sum(1 for e in day_evs if e.get("kind") == "customer_exit"),
            "handovers": sum(1 for e in day_evs if e.get("kind") == "bag_handover"),
            "shelves": sum(1 for e in day_evs if e.get("kind") == "shelf_pickup"),
            "unpaid": sum(1 for e in day_evs if (e.get("kind") == "customer_exit" and not e.get("receipt_cut")) or e.get("kind") in ("unpaid_exit_alarm", "product_stolen_alarm")),
        }
        if kind_l in ("entry", "entries", "customer_entry"):
            day_evs = [e for e in day_evs if e.get("kind") == "customer_entry"]
        elif kind_l in ("exit", "exits", "customer_exit"):
            day_evs = [e for e in day_evs if e.get("kind") == "customer_exit"]
        elif kind_l in ("handover", "handovers", "bag_handover", "bag"):
            day_evs = [e for e in day_evs if e.get("kind") == "bag_handover"]
        elif kind_l in ("shelf", "shelves", "shelf_pickup"):
            day_evs = [e for e in day_evs if e.get("kind") == "shelf_pickup"]
        elif kind_l in ("unpaid", "alarm", "alerts"):
            day_evs = [e for e in day_evs if (e.get("kind") == "customer_exit" and not e.get("receipt_cut")) or e.get("kind") in ("unpaid_exit_alarm", "product_stolen_alarm")]

        day_evs.sort(key=lambda x: str(x.get("occurred_at") or ""), reverse=True)
        buckets: Dict[str, Dict[str, Any]] = {}
        for ev in day_evs:
            hh = str(ev.get("occurred_at") or "")[11:13] or "00"
            h_key = f"{hh}:00"
            b = buckets.setdefault(h_key, {
                "hour": h_key,
                "label": f"{hh}:00 – {hh}:59",
                "entries": 0,
                "exits": 0,
                "handovers": 0,
                "shelves": 0,
                "unpaid": 0,
                "items": [],
            })
            k = ev.get("kind")
            if k == "customer_entry":
                b["entries"] += 1
            elif k == "customer_exit":
                b["exits"] += 1
                if not ev.get("receipt_cut"):
                    b["unpaid"] += 1
            elif k == "bag_handover":
                b["handovers"] += 1
            elif k == "shelf_pickup":
                b["shelves"] += 1
            elif k in ("unpaid_exit_alarm", "product_stolen_alarm"):
                b["unpaid"] += 1
            b["items"].append(ev)

        hours_sorted = [buckets[k] for k in sorted(buckets.keys(), reverse=True)]
        return {
            "ok": True,
            "date": day_s,
            "kind": kind_l,
            "available_dates": available_dates[:30],
            "summary": summary,
            "hours": hours_sorted,
        }

    def list_continuous_recordings(self, *, date_filter: Optional[str] = None) -> Dict[str, Any]:
        day_s = (str(date_filter).strip()[:10] if date_filter else get_turkey_now_str("%Y-%m-%d"))
        with self._lock:
            all_segs = list(self._continuous_segments)
            if self._active_segment and all(s.get("id") != self._active_segment.get("id") for s in all_segs):
                all_segs.append(self._active_segment)
            available_dates = sorted({str(s.get("date") or "")[:10] for s in all_segs if s.get("date")}, reverse=True)
            if day_s not in available_dates:
                available_dates.insert(0, day_s)
            matched = []
            for seg in all_segs:
                if str(seg.get("date") or "")[:10] != day_s:
                    continue
                rel = str(seg.get("clip_rel") or "")
                if not rel or not (self.storage_dir / rel).is_file():
                    continue
                raw_mins = seg.get("minutes") or {}
                motion_mins = [dict(raw_mins[mk]) for mk in sorted(raw_mins.keys())]
                matched.append({
                    "id": seg.get("id"),
                    "date": seg.get("date"),
                    "clip_rel": rel,
                    "started_at": seg.get("started_at"),
                    "ended_at": seg.get("ended_at"),
                    "start_epoch": seg.get("start_epoch"),
                    "end_epoch": seg.get("end_epoch"),
                    "duration_sec": max(0, int(float(seg.get("end_epoch") or seg.get("start_epoch") or 0) - float(seg.get("start_epoch") or 0))),
                    "active": bool(self._active_segment and self._active_segment.get("id") == seg.get("id")),
                    "motion_minutes": motion_mins,
                })
        matched.sort(key=lambda s: float(s.get("start_epoch") or 0.0), reverse=True)
        return {
            "ok": True,
            "date": day_s,
            "available_dates": available_dates[:30],
            "segments": matched,
        }

    def find_sale_evidence(
        self,
        *,
        sale_id: Optional[str] = None,
        receipt_no: Optional[str] = None,
        sold_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        sid = str(sale_id or "").strip()
        rno = str(receipt_no or "").strip()
        target_epoch: Optional[float] = None
        if sold_at:
            try:
                norm = str(sold_at).replace("T", " ").strip()[:19]
                dt = datetime.strptime(norm, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TURKEY_TZ)
                target_epoch = dt.timestamp()
            except Exception:
                target_epoch = None

        with self._lock:
            def _seg_for_epoch(ep_val: float) -> Tuple[Optional[str], int]:
                all_segs_loc = list(self._continuous_segments)
                if self._active_segment and all(s.get("id") != self._active_segment.get("id") for s in all_segs_loc):
                    all_segs_loc.append(self._active_segment)
                for seg in reversed(all_segs_loc):
                    s_ep = float(seg.get("start_epoch") or 0.0)
                    e_ep = float(seg.get("end_epoch") or s_ep + 900.0)
                    rel = str(seg.get("clip_rel") or "")
                    if s_ep - 10.0 <= ep_val <= e_ep + 30.0 and rel and (self.storage_dir / rel).is_file():
                        return rel, max(0, int(ep_val - s_ep) - 4)
                return None, 0

            linked_evs: List[Dict[str, Any]] = []
            for ev in reversed(self._events):
                if (sid and str(ev.get("linked_sale_id") or "") == sid) or (rno and str(ev.get("receipt_no") or "") == rno):
                    linked_evs.append(dict(ev))

            # Öncelik 1: Bağlı poşet teslim anı (fişin kesildiği an DEĞİL, poşetin alındığı an!)
            handover_ev = next((e for e in linked_evs if e.get("kind") == "bag_handover" or e.get("handover_clip_rel") or e.get("bag_handover_clip_rel") or e.get("handover_snapshot_rel") or e.get("bag_handover_snapshot_rel")), None)
            if handover_ev:
                hv_clip = handover_ev.get("handover_clip_rel") or handover_ev.get("bag_handover_clip_rel") or (handover_ev.get("clip_rel") if handover_ev.get("kind") == "bag_handover" else None)
                hv_off = handover_ev.get("handover_offset_sec") if handover_ev.get("handover_offset_sec") is not None else (handover_ev.get("bag_handover_offset_sec") if handover_ev.get("bag_handover_offset_sec") is not None else handover_ev.get("clip_offset_sec"))
                hv_ep = handover_ev.get("handover_epoch") or handover_ev.get("bag_handover_epoch") or (handover_ev.get("epoch") if handover_ev.get("kind") == "bag_handover" else None)
                hv_at = handover_ev.get("handover_occurred_at") or handover_ev.get("bag_handover_at") or handover_ev.get("occurred_at")
                hv_snap = handover_ev.get("handover_snapshot_rel") or handover_ev.get("bag_handover_snapshot_rel") or handover_ev.get("snapshot_rel") or handover_ev.get("sale_snapshot_rel")
                delay_s = handover_ev.get("receipt_delay_sec")
                delay_lbl = f" · Fiş {max(0, round(float(delay_s) / 60.0))} dk sonra kesildi" if delay_s and float(delay_s) >= 30 else ""
                if hv_clip and (self.storage_dir / hv_clip).is_file():
                    return {
                        "ok": True,
                        "matched": True,
                        "source": "bag_handover",
                        "moment_type": "bag_handover",
                        "clip_rel": hv_clip,
                        "start_sec": max(0, int(hv_off or 0) - 4),
                        "snapshot_rel": hv_snap,
                        "occurred_at": hv_at,
                        "receipt_delay_sec": delay_s,
                        "summary": f"🛍️ Poşet Teslim Anı ({str(hv_at or '')[-8:]}){delay_lbl}",
                    }
                if hv_ep is not None:
                    s_rel, s_off = _seg_for_epoch(float(hv_ep))
                    if s_rel:
                        return {
                            "ok": True,
                            "matched": True,
                            "source": "bag_handover",
                            "moment_type": "bag_handover",
                            "clip_rel": s_rel,
                            "start_sec": s_off,
                            "snapshot_rel": hv_snap,
                            "occurred_at": hv_at,
                            "receipt_delay_sec": delay_s,
                            "summary": f"🛍️ Poşet Teslim Anı ({str(hv_at or '')[-8:]}){delay_lbl}",
                        }

            # Öncelik 2: Diğer bağlı olaylar (shelf_pickup / customer_exit / customer_entry / sale_tagged)
            best_ev = linked_evs[0] if linked_evs else None
            if best_ev:
                clip_rel = best_ev.get("clip_rel")
                offset_sec = max(0, int(best_ev.get("clip_offset_sec") or 0) - 5) if best_ev.get("clip_offset_sec") is not None else 0
                if clip_rel and (self.storage_dir / clip_rel).is_file():
                    return {
                        "ok": True,
                        "matched": True,
                        "source": "event",
                        "moment_type": str(best_ev.get("kind") or "event"),
                        "clip_rel": clip_rel,
                        "start_sec": offset_sec,
                        "snapshot_rel": best_ev.get("handover_snapshot_rel") or best_ev.get("bag_handover_snapshot_rel") or best_ev.get("snapshot_rel") or best_ev.get("sale_snapshot_rel"),
                        "occurred_at": best_ev.get("occurred_at"),
                        "summary": best_ev.get("summary") or "",
                    }

            # Öncelik 3: Henüz bağlı değilse satıştan önceki 10 dk içindeki en yakın poşet teslim anı!
            if target_epoch is not None:
                win_sec = float(self._config.get("sale_match_window_seconds") or 600.0)
                cand_hv = next(
                    (
                        ev for ev in reversed(self._events)
                        if ev.get("kind") == "bag_handover"
                        and -15.0 <= (target_epoch - float(ev.get("epoch") or 0.0)) <= win_sec
                    ),
                    None,
                )
                if cand_hv:
                    c_rel = cand_hv.get("clip_rel")
                    c_off = max(0, int(cand_hv.get("clip_offset_sec") or 0) - 4)
                    if not (c_rel and (self.storage_dir / c_rel).is_file()):
                        c_rel, c_off = _seg_for_epoch(float(cand_hv.get("epoch") or target_epoch))
                    delay_s = max(0.0, target_epoch - float(cand_hv.get("epoch") or target_epoch))
                    if c_rel or cand_hv.get("snapshot_rel"):
                        return {
                            "ok": True,
                            "matched": True,
                            "source": "bag_handover",
                            "moment_type": "bag_handover",
                            "clip_rel": c_rel,
                            "start_sec": c_off,
                            "snapshot_rel": cand_hv.get("snapshot_rel"),
                            "occurred_at": cand_hv.get("occurred_at"),
                            "receipt_delay_sec": round(delay_s, 1),
                            "summary": f"🛍️ Poşet Teslim Anı ({str(cand_hv.get('occurred_at') or '')[-8:]}) · Fiş {max(0, round(delay_s / 60.0))} dk sonra kesildi",
                        }

                s_rel, s_off = _seg_for_epoch(target_epoch)
                if s_rel:
                    return {
                        "ok": True,
                        "matched": True,
                        "source": "continuous_segment",
                        "moment_type": "continuous_segment",
                        "clip_rel": s_rel,
                        "start_sec": max(0, s_off - 1),
                        "snapshot_rel": (best_ev or {}).get("snapshot_rel") or (best_ev or {}).get("sale_snapshot_rel"),
                        "occurred_at": sold_at,
                        "summary": f"Satış anı kaydı ({str(sold_at)[-8:]})",
                    }

            if best_ev and (best_ev.get("snapshot_rel") or best_ev.get("sale_snapshot_rel")):
                return {
                    "ok": True,
                    "matched": True,
                    "source": "snapshot_only",
                    "moment_type": str(best_ev.get("kind") or "snapshot_only"),
                    "clip_rel": None,
                    "start_sec": 0,
                    "snapshot_rel": best_ev.get("handover_snapshot_rel") or best_ev.get("bag_handover_snapshot_rel") or best_ev.get("snapshot_rel") or best_ev.get("sale_snapshot_rel"),
                    "occurred_at": best_ev.get("occurred_at"),
                    "summary": best_ev.get("summary") or "",
                }
        return {"ok": False, "matched": False, "message": "Bu satış için kayıtlı kamera görüntüsü bulunamadı."}

    def cleanup_old_recordings(self, *, now_epoch: Optional[float] = None) -> int:
        """max_storage_days süresini aşan günlük video/snapshot klasörlerini temizler."""
        ts = float(now_epoch if now_epoch is not None else time.time())
        if (ts - self._last_cleanup_epoch) < 3600.0:
            return 0
        self._last_cleanup_epoch = ts
        days = int(self._config.get("max_storage_days") or 14)
        cutoff = (get_turkey_now() - timedelta(days=days)).strftime("%Y-%m-%d")
        removed = 0
        try:
            for child in self.storage_dir.iterdir():
                if child.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", child.name) and child.name < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
                    removed += 1
            with self._lock:
                self._continuous_segments = [s for s in self._continuous_segments if str(s.get("date") or "") >= cutoff]
                self._save_continuous_index_locked()
        except Exception:
            pass
        return removed

    def list_events(self, limit: int = 60, date_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        self.evaluate_pending_pickups()
        with self._lock:
            items = list(self._events)
            if date_filter and len(str(date_filter).strip()) >= 10:
                df = str(date_filter).strip()[:10]
                items = [e for e in items if str(e.get("occurred_at") or "")[:10] == df]
            items.sort(key=lambda x: str(x.get("occurred_at") or ""), reverse=True)
            return items[: max(1, min(int(limit or 60), 200))]

    def _day_folder(self, dt_str: Optional[str] = None) -> Path:
        day_s = (dt_str or get_turkey_now_str("%Y-%m-%d"))[:10]
        folder = self.storage_dir / day_s
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _save_snapshot_bytes(self, jpeg_bytes: Optional[bytes], prefix: str, dt_str: Optional[str] = None) -> Optional[str]:
        if not jpeg_bytes:
            return None
        now_s = dt_str or get_turkey_now_str()
        hhmmss = now_s.replace("T", " ").split(" ")[1].replace(":", "")[:6] if " " in now_s.replace("T", " ") else "000000"
        folder = self._day_folder(now_s)
        fname = f"{prefix}_{hhmmss}_{uuid.uuid4().hex[:6]}.jpg"
        fpath = folder / fname
        try:
            fpath.write_bytes(jpeg_bytes)
            return f"{folder.name}/{fname}"
        except Exception:
            return None

    # ------------------------------------------------------------------
    # FİŞ KESİLDİĞİNDE MÜŞTERİ GÖRÜNTÜSÜNÜ ETİKETLE VE RAF SAYACINI EŞLEŞTİR
    # ------------------------------------------------------------------
    def notify_sale(
        self,
        *,
        sale_id: Any,
        receipt_no: Optional[str] = None,
        customer_name: Optional[str] = None,
        total_amount: float = 0.0,
        payment_method: str = "nakit",
        items_summary: str = "",
        sold_at: Optional[str] = None,
        now_epoch: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = float(now_epoch if now_epoch is not None else time.time())
        sold_str = sold_at or get_turkey_now_str()
        cust_display = (str(customer_name or "").strip() or "Mağaza Müşterisi")
        rec_no = str(receipt_no or f"#{sale_id}")

        with self._lock:
            if self._gpu_analyzer is not None:
                try:
                    win_g = float(self._config.get("sale_match_window_seconds") or 600.0)
                    if hasattr(self._gpu_analyzer, "record_late_sale"):
                        self._gpu_analyzer.record_late_sale(
                            sale_id=sale_id,
                            receipt_no=rec_no,
                            total_amount=float(total_amount or 0.0),
                            sold_ts=ts,
                            match_window_sec=win_g,
                        )
                    else:
                        self._gpu_analyzer.record_sale(
                            sale_id=sale_id,
                            receipt_no=rec_no,
                            total_amount=float(total_amount or 0.0),
                            sold_ts=ts,
                        )
                except Exception as exc:
                    logger.debug("GPU satış kaydı aktarılamadı: %s", exc)
            snap_rel = self._save_snapshot_bytes(self._latest_jpeg, f"fis_{sale_id}", sold_str)
            sale_info = {
                "sale_id": sale_id,
                "receipt_no": rec_no,
                "customer_name": cust_display,
                "total_amount": round(float(total_amount or 0.0), 2),
                "payment_method": payment_method,
                "items_summary": items_summary,
                "sold_at": sold_str,
                "epoch": ts,
                "snapshot_rel": snap_rel,
            }
            self._recent_sales.append(sale_info)
            self._recent_sales = self._recent_sales[-100:]

            # 1) Çıkış sonrası gecikmeli fiş desteği (varsayılan 10 dk): önce poşet teslim anı, sonra çıkış/raf olayı!
            win_sec = float(self._config.get("sale_match_window_seconds") or 600.0)
            best_ev: Optional[Dict[str, Any]] = None
            best_score = float("inf")
            for ev in reversed(self._events):
                k_ev = ev.get("kind")
                if k_ev not in ("bag_handover", "customer_exit", "shelf_pickup", "customer_entry", "motion_customer"):
                    continue
                if ev.get("receipt_cut"):
                    continue
                ev_ep = float(ev.get("epoch") or 0.0)
                delay = ts - ev_ep
                if not (-15.0 <= delay <= win_sec):
                    continue
                abs_d = abs(delay)
                # Düşük puan = yüksek öncelik (poşet teslimi > poşetli çıkış > raf > diğer)
                if k_ev == "bag_handover":
                    weight = 0.20
                elif k_ev == "customer_exit" and (ev.get("bag_handover_clip_rel") or ev.get("carrying_bag")):
                    weight = 0.35
                elif k_ev == "shelf_pickup":
                    weight = 0.55
                elif k_ev == "customer_exit":
                    weight = 0.70
                else:
                    weight = 1.0
                score = abs_d * weight
                if score < best_score:
                    best_score = score
                    best_ev = ev

            matched_motion = False
            match_conf = 0.0
            if best_ev is not None:
                raw_delay = max(0.0, ts - float(best_ev.get("epoch") or ts))
                match_conf = round(max(0.40, min(0.99, 1.0 - (raw_delay / max(1.0, win_sec)) * 0.55)), 2)
                hv_clip = best_ev.get("bag_handover_clip_rel") or (best_ev.get("clip_rel") if best_ev.get("kind") == "bag_handover" else None)
                hv_off = best_ev.get("bag_handover_offset_sec") if best_ev.get("bag_handover_offset_sec") is not None else (best_ev.get("clip_offset_sec") if best_ev.get("kind") == "bag_handover" else None)
                hv_snap = best_ev.get("bag_handover_snapshot_rel") or (best_ev.get("snapshot_rel") if best_ev.get("kind") == "bag_handover" else None)
                hv_ep = best_ev.get("bag_handover_epoch") or (best_ev.get("epoch") if best_ev.get("kind") == "bag_handover" else None)
                hv_at = best_ev.get("bag_handover_at") or (best_ev.get("occurred_at") if best_ev.get("kind") == "bag_handover" else None)

                best_ev["receipt_cut"] = True
                best_ev["linked_sale_id"] = sale_id
                best_ev["receipt_no"] = rec_no
                best_ev["customer_name"] = cust_display
                best_ev["sale_amount"] = sale_info["total_amount"]
                best_ev["payment_method"] = payment_method
                best_ev["items_summary"] = items_summary
                best_ev["match_confidence"] = match_conf
                best_ev["receipt_delay_sec"] = round(raw_delay, 1)
                if hv_clip:
                    best_ev["handover_clip_rel"] = hv_clip
                    best_ev["handover_offset_sec"] = hv_off
                if hv_snap:
                    best_ev["handover_snapshot_rel"] = hv_snap
                if hv_ep is not None:
                    best_ev["handover_epoch"] = hv_ep
                if hv_at:
                    best_ev["handover_occurred_at"] = hv_at
                if snap_rel and not best_ev.get("sale_snapshot_rel"):
                    best_ev["sale_snapshot_rel"] = snap_rel
                if not best_ev.get("clip_rel") and (self._active_motion_session or {}).get("clip_rel"):
                    best_ev["clip_rel"] = (self._active_motion_session or {}).get("clip_rel")
                matched_motion = True

                # Aynı müşteri track/profiline ait diğer fişsiz çıkış/giriş/teslim olaylarını da geriye dönük ödenmiş işaretle
                m_tid = best_ev.get("track_id")
                m_pid = best_ev.get("customer_profile_id")
                for rel_ev in self._events:
                    if rel_ev is best_ev or rel_ev.get("receipt_cut"):
                        continue
                    if rel_ev.get("kind") not in ("customer_exit", "customer_entry", "bag_handover"):
                        continue
                    rel_ep = float(rel_ev.get("epoch") or 0.0)
                    if not (-15.0 <= (ts - rel_ep) <= win_sec):
                        continue
                    if (m_tid is not None and rel_ev.get("track_id") == m_tid) or (m_pid and rel_ev.get("customer_profile_id") == m_pid):
                        rel_ev["receipt_cut"] = True
                        rel_ev["linked_sale_id"] = sale_id
                        rel_ev["receipt_no"] = rec_no
                        rel_ev["receipt_delay_sec"] = round(max(0.0, ts - rel_ep), 1)
                        if rel_ev.get("kind") == "customer_exit":
                            rel_ev["status"] = "customer_exited_paid"
                        if hv_clip:
                            rel_ev["handover_clip_rel"] = hv_clip
                            rel_ev["handover_offset_sec"] = hv_off
                        if hv_snap:
                            rel_ev["handover_snapshot_rel"] = hv_snap

            # Aktif müşteri izlerini ödendi olarak işaretle (kapıdan çıkarken bip bip çalmasın)
            paid_tracks = self._person_tracker.mark_active_customers_paid()

            # Müşteri profilini kesilen fişle eşleştir
            linked_profile = None
            target_prof_id = (best_ev or {}).get("customer_profile_id")
            if not target_prof_id:
                for tr in self._person_tracker.tracks.values():
                    if not tr.is_staff and tr.customer_profile_id:
                        target_prof_id = tr.customer_profile_id
                        break
            if target_prof_id:
                sale_with_clip = {**sale_info, "clip_rel": (best_ev or self._active_motion_session or {}).get("clip_rel")}
                linked_profile = self._customer_bank.link_sale(target_prof_id, sale_with_clip)

            # Açık olan 'bir şey almadan çıktı / müdahale' POS uyarılarını otomatik kapat (fiş kesildi!)
            for pr in self._pos_prompts:
                if not pr.get("resolved") and abs(ts - float(pr.get("epoch") or 0.0)) <= win_sec:
                    pr["resolved"] = True
                    pr["resolved_at"] = sold_str
                    pr["decision"] = f"auto_matched_sale:{rec_no}"
            for iv in self._pending_interventions:
                if iv.get("status") == "waiting_employee" and abs(ts - float(iv.get("epoch") or 0.0)) <= win_sec:
                    iv["status"] = "matched_sale"
            if self._continuous_alarm_active:
                self.stop_continuous_alarm(resolved_by=f"Fiş {rec_no}")

            # 2) Fiş için doğrudan kamera-fiş kaydı da oluştur (hangi fiş hangi müşteriye ait görünsün)
            c_rel_now, c_off_now = self._current_clip_ref(ts)
            if not matched_motion:
                self._events.append({
                    "id": f"cam_sale_{uuid.uuid4().hex[:10]}",
                    "kind": "sale_tagged",
                    "occurred_at": sold_str,
                    "epoch": ts,
                    "camera_model": self._config.get("camera_model") or "Tapo TC71",
                    "receipt_cut": True,
                    "linked_sale_id": sale_id,
                    "receipt_no": rec_no,
                    "customer_name": cust_display,
                    "sale_amount": sale_info["total_amount"],
                    "payment_method": payment_method,
                    "items_summary": items_summary,
                    "snapshot_rel": snap_rel,
                    "sale_snapshot_rel": snap_rel,
                    "clip_rel": c_rel_now,
                    "clip_offset_sec": c_off_now,
                    "match_confidence": 0.90 if snap_rel else 0.70,
                    "status": "matched_sale",
                    "summary": f"🧾 Fiş Kesildi ({rec_no}) — Müşteri: {cust_display} · {sale_info['total_amount']:.2f} ₺",
                })
            self._record_segment_minute(ts, sold_str, event_tag="sale")

            # 3) Bekleyen raf ürün alımlarını ('waiting_customer_exit' veya 'waiting_receipt') zaman penceresine göre eşleştir!
            matched_pickups = 0
            for pk in self._pending_pickups:
                if pk.get("status") in ("waiting_customer_exit", "waiting_receipt"):
                    pk_ep = float(pk.get("epoch") or 0.0)
                    if pk_ep > 0 and (ts - pk_ep) > max(win_sec * 2.0, 900.0):
                        continue
                    pk["status"] = "matched_sale"
                    pk["receipt_cut"] = True
                    pk["linked_sale_id"] = sale_id
                    pk["receipt_no"] = rec_no
                    pk["customer_name"] = cust_display
                    pk["sale_amount"] = sale_info["total_amount"]
                    pk["items_summary"] = items_summary
                    pk["matched_at"] = sold_str
                    pk["match_confidence"] = round(
                        max(0.45, min(0.99, 1.0 - max(0.0, ts - pk_ep) / max(1.0, win_sec * 2.0) * 0.5)),
                        2,
                    )
                    if snap_rel:
                        pk["sale_snapshot_rel"] = snap_rel
                    pk["summary"] = (
                        f"✅ Raf Ürün Alımı Fiş ile Eşleşti ({pk.get('shelf_name')}) — "
                        f"Fiş: {rec_no} · Müşteri: {cust_display} ({sale_info['total_amount']:.2f} ₺)"
                    )
                    matched_pickups += 1

            self._pending_pickups = [
                p for p in self._pending_pickups
                if p.get("status") in ("waiting_customer_exit", "waiting_receipt")
            ]
            self._save_events()

        return {
            "ok": True,
            "matched_pickups": matched_pickups,
            "matched_motion": matched_motion,
            "paid_tracks": paid_tracks,
            "match_confidence": match_conf,
            "linked_customer_profile": linked_profile,
            "snapshot_rel": snap_rel,
        }

    # ------------------------------------------------------------------
    # RAF ÜRÜN EKSİLMESİ -> MÜŞTERİ ÇIKIŞI -> 5 DK FİŞ KONTROLÜ DEVRE MOTORU
    # ------------------------------------------------------------------
    def register_shelf_depletion(
        self,
        *,
        shelf_id: str,
        shelf_name: str,
        depletion_score: float,
        before_jpeg: Optional[bytes] = None,
        after_jpeg: Optional[bytes] = None,
        clip_rel: Optional[str] = None,
        occurred_at: Optional[str] = None,
        now_epoch: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Raftan ürün alındığında (ve raftan eksildiğinde) müşteri çıkana kadar bekleyen kayıt açar."""
        ts = float(now_epoch if now_epoch is not None else time.time())
        occ_str = occurred_at or get_turkey_now_str()
        with self._lock:
            before_rel = self._save_snapshot_bytes(before_jpeg, f"raf_once_{shelf_id}", occ_str)
            after_rel = self._save_snapshot_bytes(after_jpeg, f"raf_sonra_{shelf_id}", occ_str)
            ev = {
                "id": f"pickup_{uuid.uuid4().hex[:10]}",
                "event_uuid": str(uuid.uuid4()),
                "kind": "shelf_pickup",
                "camera_model": self._config.get("camera_model") or "Tapo TC71",
                "shelf_id": shelf_id,
                "shelf_name": shelf_name,
                "depletion_score": round(float(depletion_score), 2),
                "confidence_score": round(min(0.98, max(0.55, float(depletion_score) / 35.0)), 2),
                "occurred_at": occ_str,
                "epoch": ts,
                "customer_exited_at": None,
                "customer_exit_epoch": None,
                "alert_deadline_epoch": None,
                "receipt_cut": False,
                "linked_sale_id": None,
                "receipt_no": None,
                "customer_name": None,
                "before_snapshot_rel": before_rel,
                "after_snapshot_rel": after_rel,
                "clip_rel": clip_rel or self._current_clip_ref(ts)[0],
                "clip_offset_sec": self._current_clip_ref(ts)[1],
                "status": "waiting_customer_exit",
                "summary": f"📦 Raftan Ürün Alındı ({shelf_name}) — Müşteri çıkışı ve fiş kesimi bekleniyor...",
            }
            self._events.append(ev)
            self._pending_pickups.append(ev)
            self._save_events()
            return ev

    def register_customer_exit(
        self,
        *,
        exited_at: Optional[str] = None,
        now_epoch: Optional[float] = None,
        exit_jpeg: Optional[bytes] = None,
    ) -> int:
        """Müşteri çıkış kapısından çıktığında bekleyen raf alımları için 5 dakikalık fiş sayacını başlatır."""
        ts = float(now_epoch if now_epoch is not None else time.time())
        exit_str = exited_at or get_turkey_now_str()
        wait_sec = float(self._config.get("unbilled_alert_minutes") or 5.0) * 60.0
        transitioned = 0
        with self._lock:
            exit_rel = self._save_snapshot_bytes(exit_jpeg, "cikis", exit_str) if exit_jpeg else None
            for pk in self._pending_pickups:
                if pk.get("status") == "waiting_customer_exit":
                    pk["status"] = "waiting_receipt"
                    pk["customer_exited_at"] = exit_str
                    pk["customer_exit_epoch"] = ts
                    pk["alert_deadline_epoch"] = ts + wait_sec
                    if exit_rel:
                        pk["exit_snapshot_rel"] = exit_rel
                    mins_txt = int(round(wait_sec / 60.0))
                    pk["summary"] = (
                        f"🚪 Müşteri Çıktı ({pk.get('shelf_name')}) — "
                        f"{mins_txt} dk içinde fiş kesilmezse hırsızlık uyarısı gönderilecek."
                    )
                    transitioned += 1
            if transitioned:
                self._save_events()
        return transitioned

    def evaluate_pending_pickups(self, *, now_epoch: Optional[float] = None) -> List[Dict[str, Any]]:
        """Müşteri çıkışından itibaren 5 dakika geçtiği halde fiş kesilmemiş raf eksilmeleri için
        hırsızlık/fişsiz çıkış uyarısı üretir."""
        ts = float(now_epoch if now_epoch is not None else time.time())
        wait_min = float(self._config.get("unbilled_alert_minutes") or 5.0)
        triggered: List[Dict[str, Any]] = []

        with self._lock:
            for pk in list(self._pending_pickups):
                st = pk.get("status")
                # Eğer kapı bölgesi tetiklenmeden mağaza 3 dakikadır tamamen hareketsiz kaldıysa çıkış kabul et
                if st == "waiting_customer_exit":
                    last_act = float((self._active_motion_session or {}).get("last_motion_epoch") or pk.get("epoch") or ts)
                    if (ts - float(pk.get("epoch") or ts)) >= 180 and (ts - last_act) >= 120:
                        pk["status"] = "waiting_receipt"
                        pk["customer_exited_at"] = get_turkey_now_str()
                        pk["customer_exit_epoch"] = ts
                        pk["alert_deadline_epoch"] = ts + (wait_min * 60.0)
                        st = "waiting_receipt"

                if st == "waiting_receipt":
                    deadline = float(pk.get("alert_deadline_epoch") or (float(pk.get("customer_exit_epoch") or ts) + wait_min * 60.0))
                    # Bu arada kesilmiş bir satış var mı son kez kontrol et
                    pk_start = float(pk.get("epoch") or 0.0)
                    matched_sale = next(
                        (s for s in self._recent_sales if float(s.get("epoch") or 0.0) >= pk_start - 5.0),
                        None,
                    )
                    if matched_sale:
                        pk["status"] = "matched_sale"
                        pk["receipt_cut"] = True
                        pk["linked_sale_id"] = matched_sale["sale_id"]
                        pk["receipt_no"] = matched_sale["receipt_no"]
                        pk["customer_name"] = matched_sale["customer_name"]
                        pk["sale_amount"] = matched_sale["total_amount"]
                        pk["summary"] = (
                            f"✅ Raf Ürün Alımı Fiş ile Eşleşti ({pk.get('shelf_name')}) — "
                            f"Fiş: {matched_sale['receipt_no']} ({matched_sale['customer_name']})"
                        )
                        continue

                    if ts >= deadline:
                        pk["status"] = "theft_alert_sent"
                        pk["alert_sent_at"] = get_turkey_now_str()
                        pk["beep_count"] = 3
                        mins_lbl = int(round(wait_min))
                        pk["summary"] = (
                            f"🚨 BİP BİP BİP — HIRSIZLIK UYARISI! '{pk.get('shelf_name')}' rafından "
                            f"({pk.get('occurred_at', '')[-8:]}) ürün alındı/eksildi, müşteri çıkışından sonraki "
                            f"{mins_lbl} dakika içinde hiçbir satış fişi kesilmedi!"
                        )
                        triggered.append(dict(pk))

            # Çalışan müdahale süresi dolan (ve çalışanın durdurmadığı) raf temaslı çıkışları hırsızlık olayına yükselt!
            escalated_interventions: List[Dict[str, Any]] = []
            for iv in list(self._pending_interventions):
                if iv.get("status") == "waiting_employee" and ts >= float(iv.get("deadline_epoch") or 0.0):
                    iv["status"] = "escalated_theft"
                    escalated_interventions.append(dict(iv))
            self._pending_interventions = [
                iv for iv in self._pending_interventions
                if iv.get("status") == "waiting_employee"
            ]

            self._pending_pickups = [
                p for p in self._pending_pickups
                if p.get("status") in ("waiting_customer_exit", "waiting_receipt")
            ]
            if triggered:
                self._save_events()

        for iv in escalated_interventions:
            al = self.trigger_product_stolen_alarm(
                reason=(
                    f"Müşteri ({iv.get('customer_label') or 'Ziyaretçi'}) raf teması sonrası çıktı, "
                    "çalışan müdahale süresi içinde durdurmadı!"
                ),
                shelf_name=str(iv.get("shelf_name") or "Mağaza Rafı"),
                customer_profile_id=iv.get("customer_profile_id"),
                customer_label=iv.get("customer_label"),
                snapshot_rel=iv.get("snapshot_rel"),
                now_epoch=ts,
            )
            triggered.append(al)

        for alert_ev in triggered:
            if alert_ev.get("kind") != "product_stolen_alarm":
                with self._lock:
                    self._push_pos_prompt_locked({
                        "id": f"pos_theft_{uuid.uuid4().hex[:8]}",
                        "kind": "theft_alarm_banner",
                        "severity": "critical",
                        "beep_count": 3,
                        "continuous_alarm": bool(self._config.get("continuous_theft_alarm_enabled", True)),
                        "occurred_at": alert_ev.get("alert_sent_at") or get_turkey_now_str(),
                        "epoch": ts,
                        "shelf_name": alert_ev.get("shelf_name") or "Mağaza Rafı",
                        "snapshot_rel": alert_ev.get("after_snapshot_rel") or alert_ev.get("exit_snapshot_rel"),
                        "clip_rel": alert_ev.get("clip_rel"),
                        "resolved": False,
                        "title": "🚨 HIRSIZLIK / FİŞSİZ ÇIKIŞ ALARMI — SUSTURMAK İÇİN TIKLA!",
                        "question": alert_ev.get("summary") or "Raftan ürün eksildi ve fiş kesilmedi!",
                    })
                if self._config.get("continuous_theft_alarm_enabled", True):
                    self.start_continuous_alarm(
                        reason=str(alert_ev.get("summary") or "Raf ürün eksilmesi / fişsiz çıkış"),
                        alarm_id=str(alert_ev.get("id") or ""),
                    )
                elif self._config.get("audible_alarm_enabled", True) and (ts - self._last_alarm_beep_epoch) >= 4.0:
                    self._last_alarm_beep_epoch = ts
                    trigger_bip_bip_alarm(repeat=3, freq_hz=2100, duration_ms=200, pause_ms=95)
                if callable(self.on_theft_alert) and not self.desktop_recording:
                    try:
                        self.on_theft_alert(alert_ev)
                    except Exception as exc:
                        logger.warning("Hırsızlık uyarısı callback hatası: %s", exc)

        return triggered

    def trigger_pre_exit_shelf_beep(
        self,
        *,
        reason: str,
        customer_profile_id: Optional[str] = None,
        customer_label: Optional[str] = None,
        shelf_ids: Optional[List[str]] = None,
        track_id: Optional[int] = None,
        is_suspicious: bool = False,
        snapshot_jpeg: Optional[bytes] = None,
        occurred_at: Optional[str] = None,
        now_epoch: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Dükkandan çıkmadan ÖNCE rafa el gittiğinde / usulsüzlük görüldüğünde tek 'BİP' çalar ve POS ekranına yazı çıkarır."""
        ts = float(now_epoch if now_epoch is not None else time.time())
        occ_str = occurred_at or get_turkey_now_str()
        cust_lbl = customer_label or customer_profile_id or f"İz #{track_id or '?'}"
        with self._lock:
            snap_rel = self._save_snapshot_bytes(snapshot_jpeg or self._latest_jpeg, "raf_temas", occ_str)
            if is_suspicious:
                self._customer_bank.record_incident(customer_profile_id, "suspicious")
            prompt = self._push_pos_prompt_locked({
                "id": f"pos_warn_{uuid.uuid4().hex[:10]}",
                "kind": "pos_cashier_warning",
                "severity": "warning" if not is_suspicious else "danger",
                "beep_count": 0,
                "occurred_at": occ_str,
                "epoch": ts,
                "track_id": track_id,
                "customer_profile_id": customer_profile_id,
                "customer_label": cust_lbl,
                "shelf_ids": list(shelf_ids or []),
                "snapshot_rel": snap_rel,
                "resolved": False,
                "title": "⚠️ Kasiyer Dikkat — Şüpheli Hareket" if is_suspicious else "👀 Raf Teması (Sessiz Ekran Uyarısı)",
                "question": f"{cust_lbl}: {reason}. (Sesli alarm çalmaz, yalnızca bilgi amaçlıdır.)",
            })
            self._events.append({
                "id": prompt["id"],
                "kind": "shelf_hand_probe" if not is_suspicious else "suspicious_behavior",
                "camera_model": self._config.get("camera_model") or "Tapo TC71",
                "occurred_at": occ_str,
                "epoch": ts,
                "track_id": track_id,
                "customer_profile_id": customer_profile_id,
                "customer_label": cust_lbl,
                "shelf_ids": list(shelf_ids or []),
                "snapshot_rel": snap_rel,
                "beep_count": 0,
                "status": "cashier_notified",
                "summary": f"👀 {cust_lbl} — {reason}",
            })
            self._save_events()
        return prompt

    def trigger_product_stolen_alarm(
        self,
        *,
        reason: str = "Raftan alınan ürün ödemesiz çıkarıldı / çalındı",
        shelf_name: str = "Mağaza Rafı",
        product_slot_id: Optional[str] = None,
        customer_profile_id: Optional[str] = None,
        customer_label: Optional[str] = None,
        snapshot_jpeg: Optional[bytes] = None,
        snapshot_rel: Optional[str] = None,
        occurred_at: Optional[str] = None,
        now_epoch: Optional[float] = None,
        confirmed_by_staff: bool = False,
    ) -> Dict[str, Any]:
        """Ürün çalındığında 'BİP BİP BİP' (3 kez) yüksek öncelikli alarm çalar, POS ekranına ve Patron'a hırsızlık bildirir."""
        ts = float(now_epoch if now_epoch is not None else time.time())
        occ_str = occurred_at or get_turkey_now_str()
        cust_lbl = customer_label or customer_profile_id or "Bilinmeyen Ziyaretçi"
        with self._lock:
            ev_ss = self.capture_evidence_screenshots(
                label="HIRSIZLIK ALARMI",
                customer_label=cust_lbl,
                shelf_name=shelf_name,
                dt_str=occ_str,
            )
            instant_clip = self._save_instant_incident_clip("hirsizlik_klip", occ_str)
            clip_ref = instant_clip or (self._active_motion_session or {}).get("clip_rel")
            final_snap = ev_ss.get("annotated_rel") or snapshot_rel or self._save_snapshot_bytes(snapshot_jpeg or self._latest_jpeg, "urun_calindi", occ_str)
            self._customer_bank.record_incident(customer_profile_id, "theft")
            ev = {
                "id": f"stolen_{uuid.uuid4().hex[:10]}",
                "event_uuid": str(uuid.uuid4()),
                "kind": "product_stolen_alarm",
                "confirmed_by_staff": confirmed_by_staff,
                "camera_model": self._config.get("camera_model") or "Tapo TC71",
                "shelf_name": shelf_name,
                "product_slot_id": product_slot_id,
                "customer_profile_id": customer_profile_id,
                "customer_label": cust_lbl,
                "occurred_at": occ_str,
                "epoch": ts,
                "receipt_cut": False,
                "snapshot_rel": final_snap,
                "evidence_annotated_rel": ev_ss.get("annotated_rel"),
                "person_crop_rel": ev_ss.get("person_crop_rel"),
                "clip_rel": clip_ref,
                "beep_count": 3,
                "continuous_alarm": bool(self._config.get("continuous_theft_alarm_enabled", True)),
                "beep_triggered": bool(self._config.get("audible_alarm_enabled", True)),
                "status": "product_stolen_alarm",
                "summary": (
                    f"İncelenecek kamera olayı ({shelf_name}) — {reason}"
                    if self.desktop_recording and not confirmed_by_staff else f"Kayıp ürün bildirimi ({shelf_name}) — {reason}"
                ),
            }
            self._events.append(ev)
            self._push_pos_prompt_locked({
                "id": f"pos_stolen_{uuid.uuid4().hex[:8]}",
                "kind": "theft_alarm_banner",
                "severity": "critical",
                "beep_count": 3,
                "continuous_alarm": bool(self._config.get("continuous_theft_alarm_enabled", True)),
                "occurred_at": occ_str,
                "epoch": ts,
                "customer_profile_id": customer_profile_id,
                "customer_label": cust_lbl,
                "shelf_name": shelf_name,
                "snapshot_rel": final_snap,
                "person_crop_rel": ev_ss.get("person_crop_rel"),
                "clip_rel": clip_ref,
                "resolved": False,
                "title": "🚨 SÜREKLİ HIRSIZLIK ALARMI — TIKLA KAYDI İZLE!",
                "question": f"{cust_lbl} · {shelf_name}: {reason}",
            })
            self._save_events()

        if self._config.get("continuous_theft_alarm_enabled", True):
            self.start_continuous_alarm(reason=f"{cust_lbl} · {shelf_name}: {reason}", alarm_id=ev["id"])
        elif self._config.get("audible_alarm_enabled", True):
            self._last_alarm_beep_epoch = ts
            trigger_bip_bip_alarm(repeat=3, freq_hz=2150, duration_ms=210, pause_ms=95)

        if callable(self.on_theft_alert) and (not self.desktop_recording or confirmed_by_staff):
            try:
                self.on_theft_alert(ev)
            except Exception as exc:
                logger.warning("Ürün çalınma alarmı callback hatası: %s", exc)
        return ev

    def trigger_unpaid_exit_alarm(
        self,
        *,
        reason: str = "Fişsiz / ödemesiz kapı çıkışı",
        carrying_bag: bool = False,
        shelf_ids: Optional[List[str]] = None,
        track_id: Optional[int] = None,
        snapshot_jpeg: Optional[bytes] = None,
        occurred_at: Optional[str] = None,
        now_epoch: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Fişi kesilmeden / ödemesiz kapıdan çıkışta anında bip-bip alarmı ve olay kaydı üretir."""
        ts = float(now_epoch if now_epoch is not None else time.time())
        occ_str = occurred_at or get_turkey_now_str()
        with self._lock:
            ev_ss = self.capture_evidence_screenshots(
                label="FISSIZ CIKIS",
                customer_label=f"Iz #{track_id or '?'}",
                shelf_name=", ".join(shelf_ids or []) or "Magaza",
                dt_str=occ_str,
            )
            instant_clip = self._save_instant_incident_clip("fissiz_klip", occ_str)
            clip_ref = instant_clip or (self._active_motion_session or {}).get("clip_rel")
            snap_rel = ev_ss.get("annotated_rel") or self._save_snapshot_bytes(snapshot_jpeg or self._latest_jpeg, "odemesiz_cikis", occ_str)
            ev = {
                "id": f"unpaid_{uuid.uuid4().hex[:10]}",
                "event_uuid": str(uuid.uuid4()),
                "kind": "unpaid_exit_alarm",
                "camera_model": self._config.get("camera_model") or "Tapo TC71",
                "occurred_at": occ_str,
                "epoch": ts,
                "track_id": track_id,
                "carrying_bag": bool(carrying_bag),
                "shelf_ids": list(shelf_ids or []),
                "receipt_cut": False,
                "snapshot_rel": snap_rel,
                "evidence_annotated_rel": ev_ss.get("annotated_rel"),
                "person_crop_rel": ev_ss.get("person_crop_rel"),
                "clip_rel": clip_ref,
                "status": "unpaid_exit_warning",
                "continuous_alarm": False,
                "beep_count": 0,
                "beep_triggered": False,
                "summary": (
                    f"⚠️ Eksik Fiş / Fişsiz Çıkış Uyarısı — {reason}"
                    + (" (Poşet tespit edildi)" if carrying_bag else "")
                ),
            }
            self._events.append(ev)
            self._push_pos_prompt_locked({
                "id": f"pos_unpaid_{uuid.uuid4().hex[:8]}",
                "kind": "no_purchase_exit_prompt",
                "severity": "warning",
                "beep_count": 0,
                "continuous_alarm": False,
                "occurred_at": occ_str,
                "epoch": ts,
                "track_id": track_id,
                "shelf_name": ", ".join(shelf_ids or []) or "Mağaza",
                "snapshot_rel": snap_rel,
                "person_crop_rel": ev_ss.get("person_crop_rel"),
                "clip_rel": clip_ref,
                "resolved": False,
                "title": "⚠️ Eksik Fiş / Çıkış Uyarısı (Sessiz)",
                "question": f"{reason} — Müşteri bir şey almadan çıktı, doğru mu? (Hırsızlık varsa 'Ürün Aldı'ya basın.)",
            })
            self._save_events()

        if callable(self.on_theft_alert):
            try:
                self.on_theft_alert(ev)
            except Exception as exc:
                logger.warning("Eksik fiş uyarısı callback hatası: %s", exc)
        return ev

    # ------------------------------------------------------------------
    # OPENCV RTSP CANLI TEST, GÖRÜNTÜ YAKALAMA & ARKA PLAN KAYIT İŞÇİSİ
    # ------------------------------------------------------------------
    def test_connection_and_snapshot(self, override_cfg: Optional[Dict[str, Any]] = None) -> Tuple[bool, str, Optional[bytes]]:
        cfg = dict(self._config)
        if isinstance(override_cfg, dict):
            for k, v in override_cfg.items():
                if v is not None and (k != "password" or str(v) != ""):
                    cfg[k] = v

        host = str(cfg.get("host") or "").strip()
        if not host:
            return False, "Lütfen önce Tapo TC71 kameranızın yerel IP adresini (örn. 192.168.1.50) giriniz.", None
        try:
            rtsp_url = build_tapo_rtsp_url(
                host=host,
                username=str(cfg.get("username") or ""),
                password=str(cfg.get("password") or ""),
                rtsp_port=int(cfg.get("rtsp_port") or 554),
                stream_path=str(cfg.get("analysis_stream") or "/stream2"),
            )
        except ValueError as ve:
            return False, str(ve), None

        try:
            import cv2
        except ImportError:
            return False, "OpenCV (cv2) kütüphanesi bulunamadı.", None

        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|stimeout;5000000"
        candidate_paths = []
        for sp in (cfg.get("analysis_stream") or "/stream2", cfg.get("record_stream") or "/stream1", "/stream2", "/stream1"):
            if sp not in candidate_paths:
                candidate_paths.append(sp)

        last_err_msg = ""
        for sp in candidate_paths:
            try:
                rtsp_url = build_tapo_rtsp_url(
                    host=host,
                    username=str(cfg.get("username") or ""),
                    password=str(cfg.get("password") or ""),
                    rtsp_port=int(cfg.get("rtsp_port") or 554),
                    stream_path=sp,
                )
            except ValueError as ve:
                return False, str(ve), None

            cap = cv2.VideoCapture(rtsp_url, cv2.CAP_FFMPEG)
            try:
                if not cap or not cap.isOpened():
                    last_err_msg = f"Tapo ({host}:{cfg.get('rtsp_port', 554)}{sp}) RTSP akışına bağlanılamadı."
                    continue
                ok, frame = cap.read()
                if not ok or frame is None:
                    last_err_msg = f"Tapo ({sp}) bağlantısı kuruldu ancak kare okunamadı."
                    continue
                enc_ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
                if not enc_ok:
                    last_err_msg = "Görüntü JPEG formatına dönüştürülemedi."
                    continue
                jpeg_bytes = buf.tobytes()
                with self._lock:
                    self._latest_jpeg = jpeg_bytes
                    self._latest_full_frame_bgr = frame.copy()
                    self._latest_frame_bgr = cv2.resize(frame, (320, 180))
                    self._last_frame_at = get_turkey_now_str()
                    self._last_error = None
                h, w = frame.shape[:2]
                return True, f"✅ Tapo bağlantısı başarılı ({w}x{h} · {sp}). Canlı görüntü alındı!", jpeg_bytes
            except Exception as exc:
                last_err_msg = f"Kamera bağlantı hatası: {exc}"
            finally:
                try:
                    cap.release()
                except Exception:
                    pass
        return False, last_err_msg or "Tapo RTSP akışına bağlanılamadı.", None

    def get_latest_snapshot(self) -> Optional[bytes]:
        with self._lock:
            if self._latest_jpeg:
                return self._latest_jpeg
        ok, _, jpg = self.test_connection_and_snapshot()
        return jpg if ok else None

    def process_bgr_frame(self, frame: Any, *, now_epoch: Optional[float] = None) -> Dict[str, Any]:
        """Tek bir BGR kareyi analiz eder:
        - PTZ (oynar başlıklı) kamera kayma kontrolü & bölge homografi güncellemesi
        - Çalışan tanıma (Re-ID) & müşteri sayımından hariç tutma
        - Poşet takibi ve kapı çizgisi geçiş yönüyle benzersiz müşteri giriş/çıkışı
        - Raf ürün eksilmesi (yalnızca çalışan dışı ve kamera sabitken)
        - Fişsiz kapı çıkışında anlık 'bip bip' alarmı
        """
        import cv2
        import numpy as np

        ts = float(now_epoch if now_epoch is not None else time.time())
        now_str = get_turkey_now_str()
        small = cv2.resize(frame, (320, 180))
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray_blur = cv2.GaussianBlur(gray, (7, 7), 0)
        h_s, w_s = gray_blur.shape[:2]

        enc_ok, jpg_buf = cv2.imencode(".jpg", small, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
        cur_jpeg = jpg_buf.tobytes() if enc_ok else None
        with self._lock:
            if cur_jpeg:
                self._latest_jpeg = cur_jpeg
            self._latest_frame_bgr = small.copy()
            self._latest_full_frame_bgr = frame.copy()
            self._recent_frames_ring.append(cv2.resize(frame, (640, 360)))
            self._last_frame_at = now_str

        # 0) Görüntü kalitesi / lens engeli kontrolü + PTZ kayma kontrolü
        self._frame_quality = assess_frame_quality(small)
        if self._frame_quality.get("tamper_suspected") and (ts - self._last_tamper_event_epoch) >= 120.0:
            self._last_tamper_event_epoch = ts
            with self._lock:
                self._events.append({
                    "id": f"tamper_{uuid.uuid4().hex[:10]}",
                    "kind": "camera_tamper",
                    "camera_model": self._config.get("camera_model") or "Tapo TC71",
                    "occurred_at": now_str,
                    "epoch": ts,
                    "status": "warning",
                    "summary": "⚠️ Kamera görüntüsü aşırı karanlık veya lens kapanmış olabilir.",
                })
                self._save_events()

        ptz_status = {"is_panning": False}
        if self._config.get("ptz_auto_update_enabled", True):
            ptz_status = self._ptz_tracker.update(gray_blur, now_epoch=ts)
            is_panning = bool(ptz_status.get("is_panning"))
        else:
            is_panning = False

        if self._prev_gray_small is None:
            self._prev_gray_small = gray_blur
            self._init_shelf_baselines(gray_blur, cur_jpeg)
            return {
                "motion": False,
                "pickups": [],
                "exits": 0,
                "alerts": [],
                "customer_entries": 0,
                "customer_exits": 0,
                "staff_seen": 0,
                "bags_count": 0,
                "ptz_status": ptz_status,
            }

        frame_diff = cv2.absdiff(gray_blur, self._prev_gray_small)
        self._prev_gray_small = gray_blur

        # Kamera dönerken yanlış hareket, müşteri sayımı veya raf eksilmesi alarmı üretme!
        if is_panning:
            return {
                "motion": False,
                "pickups": [],
                "exits": 0,
                "alerts": [],
                "customer_entries": 0,
                "customer_exits": 0,
                "staff_seen": 0,
                "bags_count": 0,
                "ptz_status": ptz_status,
            }

        # 0.5) Otomatik Kapı, Zemin, Masa, Raf Reyonları, Ürün Yuvaları ve Gelişmiş Ortam Temizliği Keşfi
        if self._config.get("auto_scene_discovery_enabled", True):
            auto_layout = self._scene_detector.discover_layout(small, now_epoch=ts)
            self._scene_detector.update_cleaning_activity(
                gray_blur, frame_bgr=small, timestamp_str=now_str,
            )
        else:
            auto_layout = self._scene_detector.get_layout_summary()

        # Güncel (otomatik keşfedilen veya ayarlanan + PTZ homografi ile güncellenmiş) raf & kapı bölgeleri
        cfg_shelves = self._config.get("shelf_zones") or DEFAULT_SHELF_ZONES
        if self._config.get("auto_scene_discovery_enabled", True) and auto_layout.get("shelf_zones"):
            raw_shelves = auto_layout["shelf_zones"]
        else:
            raw_shelves = cfg_shelves
        shelf_zones = (
            [self._ptz_tracker.transform_zone(z, w_s, h_s) for z in raw_shelves]
            if self._config.get("ptz_auto_update_enabled", True)
            else raw_shelves
        )
        if self._config.get("auto_scene_discovery_enabled", True) and auto_layout.get("door_zone"):
            raw_exit = auto_layout["door_zone"]
        else:
            raw_exit = self._config.get("exit_zone") or DEFAULT_EXIT_ZONE
        exit_zone = (
            self._ptz_tracker.transform_zone(raw_exit, w_s, h_s)
            if self._config.get("ptz_auto_update_enabled", True)
            else raw_exit
        )

        shelf_zones_px = []
        for zone in shelf_zones:
            zid = str(zone.get("id") or "raf-1")
            x1 = max(0, min(w_s - 4, int(float(zone.get("x", 0.06)) * w_s)))
            y1 = max(0, min(h_s - 4, int(float(zone.get("y", 0.14)) * h_s)))
            x2 = max(x1 + 4, min(w_s, int((float(zone.get("x", 0.06)) + float(zone.get("w", 0.54))) * w_s)))
            y2 = max(y1 + 4, min(h_s, int((float(zone.get("y", 0.14)) + float(zone.get("h", 0.68))) * h_s)))
            shelf_zones_px.append((zid, x1, y1, x2, y2))

        motion_thresh = float(self._config.get("motion_pixel_threshold") or 18.0)
        global_motion_ratio = float(np.mean(frame_diff > motion_thresh))
        has_motion = global_motion_ratio >= 0.012

        # 1) Kişi, Çalışan Re-ID, Müşteri Profili, Gelen-Geçen vs Giriş, Poşet ve 3 Kademeli Alarm Takibi
        tracker_res = {
            "active_tracks": [],
            "new_entries": [],
            "new_exits": [],
            "new_passerbys": [],
            "pre_exit_shelf_probes": [],
            "suspicious_tracks": [],
            "staff_seen": [],
            "bags_count": 0,
        }
        instant_alarms: List[Dict[str, Any]] = []
        if self._config.get("customer_counting_enabled", True) or self._config.get("bag_tracking_enabled", True):
            bag_low = tuple(self._config.get("bag_hsv_low") or [0, 0, 195])
            bag_high = tuple(self._config.get("bag_hsv_high") or [179, 58, 255])
            door_x = float(exit_zone.get("door_line_x", exit_zone.get("x", self._config.get("door_line_x") or 0.66)))
            if exit_zone.get("outside_side") in ("left", "right"):
                self._person_tracker.outside_side = str(exit_zone["outside_side"])
            tracker_res = self._person_tracker.update(
                small,
                now_epoch=ts,
                timestamp_str=now_str,
                is_panning=False,
                shelf_zones_px=shelf_zones_px,
                bag_hsv_low=bag_low,
                bag_hsv_high=bag_high,
                door_line_x_norm=door_x,
            )

            # Aktif kişilerin ayak izlerinden zemini ve müşteri profillerini (görselleriyle!) besle
            self._live_crowd = {
                "customers": int(tracker_res.get("active_customers_count") or 0),
                "staff": int(tracker_res.get("active_staff_count") or 0),
                "crowd_level": str(tracker_res.get("crowd_level") or "Sakin"),
            }
            if tracker_res.get("broom_detected"):
                self._broom_detected_until = max(self._broom_detected_until, ts + 6.0)
                self._active_cleaning_tool = tracker_res.get("cleaning_tool_type") or "broom"
                self._cleaning_confidence = float(tracker_res.get("cleaning_confidence") or 0.80)
                self._scene_detector.mark_tool_cleaning(
                    zone_key="tables" if self._active_cleaning_tool == "wiping" else "floor",
                    timestamp_str=now_str,
                    confidence=self._cleaning_confidence,
                )
                if (ts - self._last_cleaning_event_epoch) >= 120.0:
                    self._last_cleaning_event_epoch = ts
                    tool_tr = {
                        "broom": "Süpürge",
                        "mop": "Paspas",
                        "sweeping_motion": "Süpürme/Paspaslama",
                        "wiping": "Masa/Tezgah Silme",
                    }.get(self._active_cleaning_tool, "Temizlik Aracı")
                    with self._lock:
                        self._events.append({
                            "id": f"clean_{uuid.uuid4().hex[:10]}",
                            "kind": "cleaning_detected",
                            "camera_model": self._config.get("camera_model") or "Tapo TC71",
                            "occurred_at": now_str,
                            "epoch": ts,
                            "tool_type": self._active_cleaning_tool,
                            "confidence": round(self._cleaning_confidence, 2),
                            "snapshot_rel": self._save_snapshot_bytes(cur_jpeg, "temizlik", now_str),
                            "status": "cleaning_active",
                            "summary": f"🧹 {tool_tr} algılandı — temizlik doğrulandı (%{round(self._cleaning_confidence * 100)})",
                        })
                        self._save_events()
            broom_cleaning_now = ts <= self._broom_detected_until

            # 1.4) GTX 1070 GPU canlı analiz hattı (YOLO11s + ByteTrack + OIV7 poşet + fiş kontrol)
            gpu_an = self._get_gpu_analyzer()
            gpu_handled_counting = False
            gpu_res: Optional[Dict[str, Any]] = None
            if gpu_an is not None and not broom_cleaning_now:
                try:
                    gpu_an.update_entry_line(door_x, inside_side="left" if str(self._person_tracker.outside_side) == "right" else "right")
                    gpu_res = gpu_an.process_frame(frame, now_epoch=ts)
                    gpu_handled_counting = True
                    c_rel_g, c_off_g = self._current_clip_ref(ts)
                    with self._lock:
                        self._gpu_metrics = {
                            "vision_engine": gpu_res.get("vision_engine"),
                            "gpu_fps": gpu_res.get("gpu_fps", 0.0),
                            "total_customer_exits": gpu_res.get("total_customer_exits", 0),
                            "receipted_customer_exits": gpu_res.get("receipted_customer_exits", 0),
                            "unreceipted_customer_exits": gpu_res.get("unreceipted_customer_exits", 0),
                            "unreceipted_exit_rate_pct": gpu_res.get("unreceipted_exit_rate_pct", 0.0),
                            "vision_libraries": gpu_res.get("vision_libraries") or {},
                        }
                        for hv in (gpu_res.get("new_bag_handovers") or []):
                            hv_tid = int(hv["track_id"])
                            hv_snap = self._save_snapshot_bytes(cur_jpeg, "poset_teslim", now_str)
                            hv_lbl = str(hv.get("customer_label") or f"Müşteri #{hv_tid}")
                            self._track_handovers[hv_tid] = {
                                "snapshot_rel": hv_snap,
                                "clip_rel": c_rel_g,
                                "offset_sec": c_off_g,
                                "epoch": ts,
                                "occurred_at": now_str,
                            }
                            self._events.append({
                                "id": f"hv_g_{uuid.uuid4().hex[:10]}",
                                "kind": "bag_handover",
                                "camera_model": self._config.get("camera_model") or "Tapo TC71",
                                "occurred_at": now_str,
                                "epoch": ts,
                                "track_id": hv_tid,
                                "customer_label": hv_lbl,
                                "confidence": hv.get("confidence", 0.8),
                                "reason": hv.get("reason", "Yeni poşet teslimi"),
                                "receipt_cut": False,
                                "snapshot_rel": hv_snap,
                                "clip_rel": c_rel_g,
                                "clip_offset_sec": c_off_g,
                                "status": "bag_handed_over",
                                "summary": f"🛍️ Poşet Teslim Edildi ({hv_lbl}) — {hv.get('reason', 'Mağaza poşeti')}",
                            })
                            self._record_segment_minute(ts, now_str, motion_score=1.0, event_tag="bag_handover")
                        lbls_g = gpu_res.get("track_labels") or {}
                        for gid in (gpu_res.get("new_entry_ids") or []):
                            snap_ge = self._save_snapshot_bytes(cur_jpeg, "musteri_giris", now_str)
                            cl_ge = lbls_g.get(str(gid)) or f"Müşteri #{gid}"
                            self._events.append({
                                "id": f"entry_g_{uuid.uuid4().hex[:10]}",
                                "kind": "customer_entry",
                                "camera_model": self._config.get("camera_model") or "Tapo TC71",
                                "occurred_at": now_str,
                                "epoch": ts,
                                "track_id": gid,
                                "customer_label": cl_ge,
                                "receipt_cut": False,
                                "snapshot_rel": snap_ge,
                                "clip_rel": c_rel_g,
                                "clip_offset_sec": c_off_g,
                                "status": "customer_entered",
                                "summary": f"🟢 Müşteri Dükkana Girdi ({cl_ge})",
                            })
                            self._record_segment_minute(ts, now_str, event_tag="entry")
                        for gid in (gpu_res.get("new_exit_ids") or []):
                            snap_gx = self._save_snapshot_bytes(cur_jpeg, "musteri_cikis", now_str)
                            cl_gx = lbls_g.get(str(gid)) or f"Müşteri #{gid}"
                            hv_info = self._track_handovers.pop(int(gid), None) or {}
                            paid_gx = any(float(s.get("epoch") or 0.0) >= ts - 600.0 for s in self._recent_sales)
                            self._events.append({
                                "id": f"exit_g_{uuid.uuid4().hex[:10]}",
                                "kind": "customer_exit",
                                "camera_model": self._config.get("camera_model") or "Tapo TC71",
                                "occurred_at": now_str,
                                "epoch": ts,
                                "track_id": gid,
                                "customer_label": cl_gx,
                                "carrying_bag": bool(hv_info),
                                "bag_handover_snapshot_rel": hv_info.get("snapshot_rel"),
                                "bag_handover_clip_rel": hv_info.get("clip_rel"),
                                "bag_handover_offset_sec": hv_info.get("offset_sec"),
                                "bag_handover_epoch": hv_info.get("epoch"),
                                "bag_handover_at": hv_info.get("occurred_at"),
                                "receipt_cut": paid_gx,
                                "snapshot_rel": snap_gx,
                                "clip_rel": c_rel_g,
                                "clip_offset_sec": c_off_g,
                                "status": "customer_exited_paid" if paid_gx else "customer_exited_unpaid",
                                "summary": f"🚪 Müşteri Çıkışı ({cl_gx}) — {'✅ Fiş kesildi' if paid_gx else '⚠️ Fiş kesilmedi'}" + (" · 🛍️ Poşetli" if hv_info else ""),
                            })
                            self._record_segment_minute(ts, now_str, event_tag="exit")
                        if gpu_res.get("new_entry_ids") or gpu_res.get("new_exit_ids"):
                            self._save_events()
                        for r_al in (gpu_res.get("receipt_alerts") or []):
                            if (ts - self._last_receipt_check_epoch) < 10.0:
                                continue
                            self._last_receipt_check_epoch = ts
                            snap_rc = self._save_snapshot_bytes(cur_jpeg, "fis_kontrol", now_str)
                            # Aynı anda en fazla 1 açık fiş kontrol uyarısı tut (gürültüsüz ekran)
                            for old_pr in self._pos_prompts:
                                if not old_pr.get("resolved") and old_pr.get("kind") == "receipt_check_prompt":
                                    old_pr["resolved"] = True
                                    old_pr["resolved_at"] = now_str
                                    old_pr["decision"] = "superseded"
                            c_lbl = str(r_al.get("customer_label") or "Müşteri")
                            conf_pct = round(float(r_al.get("confidence") or 0.65) * 100)
                            self._push_pos_prompt_locked({
                                "id": f"rcpt_chk_{uuid.uuid4().hex[:8]}",
                                "kind": "receipt_check_prompt",
                                "severity": "warning",
                                "beep_count": 0,
                                "occurred_at": now_str,
                                "epoch": ts,
                                "customer_label": c_lbl,
                                "confidence_pct": conf_pct,
                                "snapshot_rel": snap_rc,
                                "clip_rel": (self._active_motion_session or {}).get("clip_rel"),
                                "resolved": False,
                                "title": "🧾 Fiş Kontrol Et",
                                "question": f"{c_lbl} çıkış yaptı ve eşleşen fiş görünmüyor (Güven: %{conf_pct}). Lütfen kontrol edin.",
                            })
                except Exception as exc:
                    logger.debug("GPU canlı analiz kare hatası: %s", exc)

            # 1.5) Şifreli yüz kasası (Birdal, Emirhan, Ömer, sohbet misafirleri) ile eşleştir & kütüphaneyi otomatik geliştir
            self._match_faces_on_tracks(frame, tracker_res, ts, now_str)

            with self._lock:
                # Sonradan çalışan veya süpürge tutan olarak tanınan izlerin yanlış müşteri girişini geri al!
                for tr_st in tracker_res.get("newly_identified_staff", []):
                    self._events = [
                        e for e in self._events
                        if not (e.get("kind") == "customer_entry" and e.get("track_id") == tr_st.track_id)
                    ]

                for tr in tracker_res["active_tracks"]:
                    bx, by, bw_t, bh_t = tr.box
                    self._scene_detector.record_footpoint((bx + bw_t / 2.0) / float(w_s), min(0.99, (by + bh_t) / float(h_s)))
                    if not tr.is_staff and not tr.holding_broom and tr.dwell_seconds >= 45.0 and tr.embedding is not None:
                        auto_photo = self._save_person_portrait(tr.box, "staff_thumbs", f"auto_staff_{tr.track_id}") if tr.dwell_seconds >= 420.0 else None
                        promoted = self._auto_staff_learner.observe_track(
                            tr,
                            now_epoch=ts,
                            timestamp_str=now_str,
                            photo_rel=auto_photo,
                            staff_bank=self._staff_bank,
                        )
                        if promoted:
                            self._events = [
                                e for e in self._events
                                if not (e.get("kind") == "customer_entry" and e.get("track_id") == tr.track_id)
                            ]
                            self._events.append({
                                "id": f"autostaff_{uuid.uuid4().hex[:8]}",
                                "kind": "auto_staff_learned",
                                "occurred_at": now_str,
                                "epoch": ts,
                                "staff_id": promoted["id"],
                                "staff_name": promoted["name"],
                                "status": "staff_auto_learned",
                                "summary": f"🤖 Yeni çalışan otomatik tanındı: {promoted['name']}",
                            })
                            self._save_events()
                    if not tr.is_staff and not tr.holding_broom and tr.customer_profile_id is None and tr.embedding is not None:
                        prof = self._customer_bank.identify_or_create(tr.embedding, timestamp=now_str)
                        tr.customer_profile_id = prof["id"]
                        tr.customer_label = prof["label"]
                        portrait = self._save_person_portrait(tr.box, "customer_thumbs", f"cust_{prof['id']}")
                        if portrait:
                            self._customer_bank.set_photo(prof["id"], portrait)

                # Kapı önünden dükkana girmeden gelip geçenler
                for tr in tracker_res["new_passerbys"]:
                    self._scene_detector.record_track_boundary_point(tr.centroid[0] / float(w_s), tr.centroid[1] / float(h_s))
                    self._events.append({
                        "id": f"pass_{uuid.uuid4().hex[:10]}",
                        "kind": "passerby_detected",
                        "camera_model": self._config.get("camera_model") or "Tapo TC71",
                        "occurred_at": now_str,
                        "epoch": ts,
                        "track_id": tr.track_id,
                        "status": "passed_outside",
                        "summary": f"🚶‍♂️ Kapı Önünden Geçen Kişi (Dükkana girmedi · İz #{tr.track_id})",
                    })

                for tr in tracker_res["staff_seen"]:
                    self._events.append({
                        "id": f"staff_{uuid.uuid4().hex[:10]}",
                        "kind": "staff_seen",
                        "camera_model": self._config.get("camera_model") or "Tapo TC71",
                        "occurred_at": now_str,
                        "epoch": ts,
                        "staff_id": tr.staff_id,
                        "staff_name": tr.staff_name,
                        "staff_score": round(tr.staff_score, 3),
                        "status": "staff_excluded",
                        "summary": f"👤 Çalışan algılandı ({tr.staff_name}) — Müşteri sayımına eklenmedi.",
                    })

                for tr in ([] if gpu_handled_counting else (tracker_res.get("new_bag_handovers") or [])):
                    c_rel_h, c_off_h = self._current_clip_ref(ts)
                    snap_h = self._save_snapshot_bytes(cur_jpeg, "poset_teslim", now_str)
                    tr.bag_handover_snapshot_rel = snap_h
                    tr.bag_handover_clip_rel = c_rel_h
                    tr.bag_handover_offset_sec = c_off_h
                    lbl_h = tr.customer_label or f"İz #{tr.track_id}"
                    self._track_handovers[tr.track_id] = {
                        "snapshot_rel": snap_h,
                        "clip_rel": c_rel_h,
                        "offset_sec": c_off_h,
                        "epoch": ts,
                        "occurred_at": now_str,
                    }
                    self._events.append({
                        "id": f"hv_{uuid.uuid4().hex[:10]}",
                        "kind": "bag_handover",
                        "camera_model": self._config.get("camera_model") or "Tapo TC71",
                        "occurred_at": now_str,
                        "epoch": ts,
                        "track_id": tr.track_id,
                        "customer_profile_id": tr.customer_profile_id,
                        "customer_label": lbl_h,
                        "receipt_cut": False,
                        "snapshot_rel": snap_h,
                        "clip_rel": c_rel_h,
                        "clip_offset_sec": c_off_h,
                        "status": "bag_handed_over",
                        "summary": f"🛍️ Poşet Teslim Edildi ({lbl_h})",
                    })
                    self._record_segment_minute(ts, now_str, motion_score=1.0, event_tag="bag_handover")

                for tr in ([] if gpu_handled_counting else tracker_res["new_entries"]):
                    self._scene_detector.record_track_boundary_point(tr.centroid[0] / float(w_s), tr.centroid[1] / float(h_s))
                    snap_rel = self._save_snapshot_bytes(cur_jpeg, "musteri_giris", now_str)
                    if tr.customer_profile_id is None:
                        prof = self._customer_bank.identify_or_create(tr.embedding, timestamp=now_str, snapshot_rel=snap_rel)
                        tr.customer_profile_id = prof["id"]
                        tr.customer_label = prof["label"]
                        portrait = self._save_person_portrait(tr.box, "customer_thumbs", f"cust_{prof['id']}")
                        if portrait:
                            self._customer_bank.set_photo(prof["id"], portrait)
                    else:
                        portrait = self._save_person_portrait(tr.box, "customer_thumbs", f"cust_{tr.customer_profile_id}")
                        self._customer_bank.increment_visit(tr.customer_profile_id, timestamp=now_str, snapshot_rel=snap_rel, photo_rel=portrait)
                    self._events.append({
                        "id": f"entry_{uuid.uuid4().hex[:10]}",
                        "kind": "customer_entry",
                        "camera_model": self._config.get("camera_model") or "Tapo TC71",
                        "occurred_at": now_str,
                        "epoch": ts,
                        "track_id": tr.track_id,
                        "customer_profile_id": tr.customer_profile_id,
                        "customer_label": tr.customer_label,
                        "carrying_bag": tr.carrying_bag,
                        "receipt_cut": False,
                        "snapshot_rel": snap_rel,
                        "clip_rel": self._current_clip_ref(ts)[0],
                        "clip_offset_sec": self._current_clip_ref(ts)[1],
                        "status": "customer_entered",
                        "summary": f"🟢 Müşteri Dükkana Girdi ({tr.customer_label or f'İz #{tr.track_id}'})",
                    })
                    self._record_segment_minute(ts, now_str, event_tag="entry")

            # A track touching a shelf is not an incident on the desktop.
            if not self.desktop_recording:
                # Dükkandan çıkmadan ÖNCE rafa el uzatma -> 1x BİP + Kasiyer POS uyarısı
                for tr in tracker_res["pre_exit_shelf_probes"]:
                    self.trigger_pre_exit_shelf_beep(
                        reason="Rafa el uzattı ve henüz ödeme/fiş yapmadı",
                        customer_profile_id=tr.customer_profile_id,
                        customer_label=tr.customer_label,
                        shelf_ids=tr.shelf_ids,
                        track_id=tr.track_id,
                        is_suspicious=False,
                        snapshot_jpeg=cur_jpeg,
                        occurred_at=now_str,
                        now_epoch=ts,
                    )

                # İçeride şüpheli/usulsüz hareket -> 1x BİP + Kasiyer POS kırmızı uyarı yazısı
                for tr in tracker_res["suspicious_tracks"]:
                    reasons_txt = ", ".join(tr.suspicion_reasons) or "Şüpheli raf ve poşet hareketi"
                    self.trigger_pre_exit_shelf_beep(
                        reason=f"Usulsüz/şüpheli hareket ({reasons_txt})",
                        customer_profile_id=tr.customer_profile_id,
                        customer_label=tr.customer_label,
                        shelf_ids=tr.shelf_ids,
                        track_id=tr.track_id,
                        is_suspicious=True,
                        snapshot_jpeg=cur_jpeg,
                        occurred_at=now_str,
                        now_epoch=ts,
                    )

            # Dükkandan Çıkış: 1) Bir şey almadan çıktıysa POS'ta sor, 2) Raf teması varsa 2x BİP BİP + çalışan müdahale sayacı, 3) Ürün eksildiyse 3x BİP BİP BİP!
            for tr in ([] if gpu_handled_counting else tracker_res["new_exits"]):
                with self._lock:
                    self._scene_detector.record_track_boundary_point(tr.centroid[0] / float(w_s), tr.centroid[1] / float(h_s))
                    snap_rel = self._save_snapshot_bytes(cur_jpeg, "musteri_cikis", now_str)
                    has_paid = bool(tr.has_receipt) or any(
                        float(s.get("epoch") or 0.0) >= tr.first_seen_epoch - 5.0
                        for s in self._recent_sales
                    )
                    cust_lbl = tr.customer_label or tr.customer_profile_id or f"İz #{tr.track_id}"
                    hv_c = self._track_handovers.pop(tr.track_id, None) or {}
                    self._events.append({
                        "id": f"exit_{uuid.uuid4().hex[:10]}",
                        "kind": "customer_exit",
                        "camera_model": self._config.get("camera_model") or "Tapo TC71",
                        "occurred_at": now_str,
                        "epoch": ts,
                        "track_id": tr.track_id,
                        "customer_profile_id": tr.customer_profile_id,
                        "customer_label": cust_lbl,
                        "carrying_bag": tr.carrying_bag,
                        "bag_handover_snapshot_rel": hv_c.get("snapshot_rel") or tr.bag_handover_snapshot_rel,
                        "bag_handover_clip_rel": hv_c.get("clip_rel") or tr.bag_handover_clip_rel,
                        "bag_handover_offset_sec": hv_c.get("offset_sec") if hv_c.get("offset_sec") is not None else tr.bag_handover_offset_sec,
                        "bag_handover_epoch": hv_c.get("epoch") or tr.bag_handover_epoch,
                        "bag_handover_at": hv_c.get("occurred_at") or tr.bag_handover_at,
                        "touched_shelf": tr.touched_shelf,
                        "shelf_ids": list(tr.shelf_ids),
                        "receipt_cut": has_paid,
                        "snapshot_rel": snap_rel,
                        "clip_rel": self._current_clip_ref(ts)[0],
                        "clip_offset_sec": self._current_clip_ref(ts)[1],
                        "status": "customer_exited_paid" if has_paid else "customer_exited_unpaid",
                        "summary": (
                            f"🚪 Müşteri Çıkışı ({cust_lbl}) — "
                            + ("✅ Fiş kesildi" if has_paid else "⚠️ Fiş kesilmedi")
                            + (" · Poşetli" if tr.carrying_bag else "")
                        ),
                    })

                if not has_paid:
                    has_product_missing = bool(self._pending_pickups)
                    store_bag_acquired = bool(tr.carrying_bag and not tr.entered_with_bag)
                    if has_product_missing and self._config.get("unpaid_exit_instant_alarm", True):
                        # Gerçekten raftan ürün eksildiği tespit edilmiş ve fişsiz çıkılmış -> hırsızlık alarmı!
                        al = self.trigger_product_stolen_alarm(
                            reason=f"{cust_lbl} raftan alınan ürünle fişsiz çıkış yaptı!",
                            shelf_name=str(self._pending_pickups[-1].get("shelf_name") or "Mağaza Rafı"),
                            customer_profile_id=tr.customer_profile_id,
                            customer_label=cust_lbl,
                            snapshot_rel=snap_rel,
                            occurred_at=now_str,
                            now_epoch=ts,
                        )
                        instant_alarms.append(al)
                    elif tr.entered_with_bag and not has_product_missing:
                        # Müşteri dışarıdan zaten elinde poşetle gelmişti ve raftan ürün eksilmedi -> Hırsızlık / eksik fiş DEME!
                        pass
                    elif (store_bag_acquired or (tr.touched_shelf and tr.shelf_reach_frames >= 8)) and self._config.get("ask_on_no_purchase_exit", True):
                        # Eksik fiş şüphesi -> SADECE EKRANA SESSİZ UYARI gönder (bip ötmez!)
                        al = self.trigger_unpaid_exit_alarm(
                            reason=f"{cust_lbl} fişsiz çıkış yaptı",
                            carrying_bag=store_bag_acquired,
                            shelf_ids=tr.shelf_ids,
                            track_id=tr.track_id,
                            snapshot_jpeg=cur_jpeg,
                            occurred_at=now_str,
                            now_epoch=ts,
                        )
                        instant_alarms.append(al)
                    elif self._config.get("ask_on_no_purchase_exit", True):
                        # Normal almadan çıkış -> SADECE ekrana sessiz onay sorusu sor (bip ötmez!)
                        with self._lock:
                            self._push_pos_prompt_locked({
                                "id": f"pos_ask_{uuid.uuid4().hex[:8]}",
                                "kind": "no_purchase_exit_prompt",
                                "severity": "info",
                                "beep_count": 0,
                                "occurred_at": now_str,
                                "epoch": ts,
                                "customer_profile_id": tr.customer_profile_id,
                                "customer_label": cust_lbl,
                                "snapshot_rel": snap_rel,
                                "resolved": False,
                                "title": "🤔 Müşteri Çıkış Doğrulaması",
                                "question": f"Müşteri ({cust_lbl}) bir şey almadan çıktı, doğru mu?",
                            })

            with self._lock:
                if (
                    tracker_res["staff_seen"]
                    or tracker_res["new_entries"]
                    or tracker_res["new_exits"]
                    or tracker_res["new_passerbys"]
                ):
                    self._save_events()

        # Çalışan veya süpürge/paspas ile temizlik yapan kişi aktifse gereksiz alarm/raf kaydını tamamen bastır!
        broom_cleaning_now = ts <= self._broom_detected_until
        staff_only_active = (
            broom_cleaning_now
            or (
                self._config.get("staff_exclusion_enabled", True)
                and bool(tracker_res["active_tracks"])
                and all((tr.is_staff or tr.holding_broom) for tr in tracker_res["active_tracks"])
            )
        )

        # 2) Potansiyel müşteri hareket oturumu takibi
        if has_motion and self._config.get("motion_detection_enabled", True) and not staff_only_active:
            with self._lock:
                if self._active_motion_session is None or (ts - float(self._active_motion_session.get("last_motion_epoch") or 0)) > 45.0:
                    snap_rel = self._save_snapshot_bytes(cur_jpeg, "musteri_hareket", now_str)
                    sess = {
                        "id": f"mot_{uuid.uuid4().hex[:10]}",
                        "kind": "motion_customer",
                        "camera_model": self._config.get("camera_model") or "Tapo TC71",
                        "occurred_at": now_str,
                        "epoch": ts,
                        "last_motion_epoch": ts,
                        "receipt_cut": False,
                        "linked_sale_id": None,
                        "receipt_no": None,
                        "customer_name": None,
                        "snapshot_rel": snap_rel,
                        "clip_rel": None,
                        "status": "customer_detected",
                        "summary": "🚶 Potansiyel Müşteri Hareketi Algılandı — Fiş durumu takip ediliyor",
                    }
                    self._active_motion_session = sess
                    self._events.append(sess)
                    self._save_events()
                else:
                    self._active_motion_session["last_motion_epoch"] = ts

        # 3) Raf Bölgeleri (Shelf ROI) Ürün Eksilmesi Takibi
        new_pickups: List[Dict[str, Any]] = []
        if self._config.get("shelf_guard_enabled", True) and not staff_only_active:
            depletion_thr = float(self._config.get("shelf_depletion_threshold") or 14.0)
            for zone, (zid, x1, y1, x2, y2) in zip(shelf_zones, shelf_zones_px):
                zname = str(zone.get("name") or "Raf")
                roi_cur = gray_blur[y1:y2, x1:x2]
                roi_motion = float(np.mean(frame_diff[y1:y2, x1:x2] > motion_thresh))
                st = self._shelf_states.setdefault(zid, {
                    "baseline": roi_cur.copy(),
                    "baseline_jpeg": cur_jpeg,
                    "interacting": False,
                    "quiet_frames": 0,
                    "last_pickup_epoch": 0.0,
                })
                if st["baseline"].shape != roi_cur.shape:
                    st["baseline"] = roi_cur.copy()
                    st["baseline_jpeg"] = cur_jpeg
                    st["interacting"] = False
                    st["quiet_frames"] = 0
                    continue

                if roi_motion >= 0.025:
                    st["interacting"] = True
                    st["quiet_frames"] = 0
                else:
                    if st["interacting"]:
                        st["quiet_frames"] += 1
                        if st["quiet_frames"] >= 3:
                            base_f = st["baseline"].astype("float32")
                            cur_f = roi_cur.astype("float32")
                            base_norm = base_f - float(np.mean(base_f))
                            cur_norm = cur_f - float(np.mean(cur_f))
                            structural_score = float(np.mean(np.abs(cur_norm - base_norm)))
                            st["interacting"] = False
                            st["quiet_frames"] = 0
                            if structural_score >= depletion_thr and (ts - float(st["last_pickup_epoch"])) >= 10.0:
                                st["last_pickup_epoch"] = ts
                                pk_ev = self.register_shelf_depletion(
                                    shelf_id=zid,
                                    shelf_name=zname,
                                    depletion_score=structural_score,
                                    before_jpeg=st.get("baseline_jpeg"),
                                    after_jpeg=cur_jpeg,
                                    now_epoch=ts,
                                )
                                new_pickups.append(pk_ev)
                            st["baseline"] = roi_cur.copy()
                            st["baseline_jpeg"] = cur_jpeg
                    else:
                        st["baseline"] = cv2.addWeighted(st["baseline"], 0.92, roi_cur, 0.08, 0)
                        if cur_jpeg:
                            st["baseline_jpeg"] = cur_jpeg

        # 3.5) Otomatik Tespit Edilen Ürün Yuvalarında Tekil Ürün Eksilmesi (Raftan Ürün Alındı!) Kontrolü
        if self._config.get("shelf_guard_enabled", True) and self._config.get("auto_scene_discovery_enabled", True) and not staff_only_active:
            active_boxes = [tr.box for tr in tracker_res["active_tracks"]]
            taken_prods = self._scene_detector.check_stolen_or_taken_products(
                small,
                active_person_boxes=active_boxes,
                depletion_threshold=max(16.0, float(self._config.get("shelf_depletion_threshold") or 14.0) + 4.0),
            )
            for tp in taken_prods[:2]:
                if not any((ts - float(p.get("epoch") or 0.0)) < 8.0 for p in self._pending_pickups):
                    pk_ev = self.register_shelf_depletion(
                        shelf_id=str(tp.get("shelf_id") or "oto-raf-1"),
                        shelf_name=f"{tp.get('shelf_name', 'Raf')} ({tp.get('id')})",
                        depletion_score=float(tp.get("depletion_score") or 22.0),
                        after_jpeg=cur_jpeg,
                        now_epoch=ts,
                    )
                    new_pickups.append(pk_ev)

        # 4) Çıkış Kapısı Bölgesi (Exit ROI) Kontrolü
        exits_triggered = 0
        if not self.desktop_recording and self._pending_pickups and not staff_only_active:
            ex1 = max(0, min(w_s - 4, int(float(exit_zone.get("x", 0.66)) * w_s)))
            ey1 = max(0, min(h_s - 4, int(float(exit_zone.get("y", 0.08)) * h_s)))
            ex2 = max(ex1 + 4, min(w_s, int((float(exit_zone.get("x", 0.66)) + float(exit_zone.get("w", 0.30))) * w_s)))
            ey2 = max(ey1 + 4, min(h_s, int((float(exit_zone.get("y", 0.08)) + float(exit_zone.get("h", 0.82))) * h_s)))
            exit_motion = float(np.mean(frame_diff[ey1:ey2, ex1:ex2] > motion_thresh))
            if exit_motion >= 0.03:
                ready_for_exit = any(
                    p.get("status") == "waiting_customer_exit" and (ts - float(p.get("epoch") or 0)) >= 2.0
                    for p in self._pending_pickups
                )
                if ready_for_exit:
                    exits_triggered = self.register_customer_exit(now_epoch=ts, exit_jpeg=cur_jpeg)

        alerts = self.evaluate_pending_pickups(now_epoch=ts)
        recording_tracks = tracker_res["active_tracks"]
        if self.desktop_recording:
            if self._recording_person_detector is None:
                if hasattr(cv2, "HOGDescriptor") and hasattr(cv2, "HOGDescriptor_getDefaultPeopleDetector"):
                    hog = cv2.HOGDescriptor()
                    hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
                    self._recording_person_detector = hog
                else:
                    # OpenCV 5.x removed legacy HOGDescriptor; use PersonAndBagTracker confirmed tracks directly.
                    self._recording_person_detector = False
            if self._recording_person_detector:
                if 0.008 <= global_motion_ratio <= 0.45 and (
                    self._recording_people_checked is None or ts - self._recording_people_checked >= 0.65
                ):
                    sample = cv2.resize(small, (480, 270))
                    boxes, weights = self._recording_person_detector.detectMultiScale(
                        sample, winStride=(8, 8), padding=(8, 8), scale=1.08,
                    )
                    self._recording_people = [
                        tuple(round(int(coordinate) / 1.5) for coordinate in box)
                        for box, confidence in zip(boxes, weights) if float(confidence) >= 0.42
                    ]
                    self._recording_people_checked = ts
                if self._recording_people_checked is None or ts - self._recording_people_checked > 1.25:
                    self._recording_people = []
                recording_tracks = recording_person_tracks(recording_tracks, self._recording_people, ts)
            else:
                recording_tracks = [
                    tr for tr in recording_tracks
                    if tr.last_side == "inside"
                    and (ts - tr.last_seen_epoch) <= 0.6
                    and (ts - tr.first_seen_epoch) >= 0.6
                    and tr.box[2] >= 14 and tr.box[3] >= 28
                ]

        person_motion = False
        for track in recording_tracks:
            x, y, width, height = track.box
            region = frame_diff[y:y + height, x:x + width]
            if region.size and np.mean(region > motion_thresh) >= 0.035:
                person_motion = True
                break
        # Eğilerek süpürge/paspas tutan kişiyi HOG kaçırsa bile aktif temizlik izini kayda al
        cleaning_tracks_direct = [
            tr for tr in tracker_res["active_tracks"]
            if tr.holding_broom and tr.last_side == "inside" and tr.inside_frames >= 2
        ]
        cleaning_tools = any(track.holding_broom for track in recording_tracks) or bool(cleaning_tracks_direct)
        if cleaning_tools and not person_motion:
            person_motion = global_motion_ratio >= 0.008
        return {
            "motion": has_motion,
            "motion_for_recording": person_motion and 0.008 <= global_motion_ratio <= 0.45
                                    and self._config.get("motion_detection_enabled", True),
            "cleaning_detected": cleaning_tools,
            "cleaning_tool_type": tracker_res.get("cleaning_tool_type"),
            "frame_quality": dict(self._frame_quality),
            "live_crowd": dict(self._live_crowd),
            "pickups": new_pickups,
            "exits": exits_triggered,
            "alerts": alerts + instant_alarms,
            "customer_entries": len(gpu_res.get("new_entry_ids") or []) if (gpu_handled_counting and gpu_res) else len(tracker_res["new_entries"]),
            "customer_exits": len(gpu_res.get("new_exit_ids") or []) if (gpu_handled_counting and gpu_res) else len(tracker_res["new_exits"]),
            "staff_seen": len(tracker_res["staff_seen"]),
            "bags_count": int(tracker_res["bags_count"]),
            "ptz_status": ptz_status,
        }

    def _init_shelf_baselines(self, gray_blur: Any, cur_jpeg: Optional[bytes]) -> None:
        h_s, w_s = gray_blur.shape[:2]
        for zone in (self._config.get("shelf_zones") or DEFAULT_SHELF_ZONES):
            zid = str(zone.get("id") or "raf-1")
            x1 = max(0, min(w_s - 4, int(float(zone.get("x", 0.06)) * w_s)))
            y1 = max(0, min(h_s - 4, int(float(zone.get("y", 0.14)) * h_s)))
            x2 = max(x1 + 4, min(w_s, int((float(zone.get("x", 0.06)) + float(zone.get("w", 0.54))) * w_s)))
            y2 = max(y1 + 4, min(h_s, int((float(zone.get("y", 0.14)) + float(zone.get("h", 0.68))) * h_s)))
            self._shelf_states[zid] = {
                "baseline": gray_blur[y1:y2, x1:x2].copy(),
                "baseline_jpeg": cur_jpeg,
                "interacting": False,
                "quiet_frames": 0,
                "last_pickup_epoch": 0.0,
            }

    def start_worker(self) -> bool:
        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                return True
            if not self._config.get("enabled") or not self._config.get("host"):
                return False
            self._stop_event.clear()
            self._worker_thread = threading.Thread(target=self._worker_loop, name="TapoTC71Guardian", daemon=True)
            self._worker_thread.start()
            return True

    def stop_worker(self) -> None:
        self._stop_event.set()
        self._connected = False

    def list_cleaning_clips(self, date_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            matches = [
                dict(event) for event in reversed(self._events)
                if event.get("kind") == "cleaning_clip"
                and (not date_filter or str(event.get("occurred_at", "")).startswith(date_filter))
            ]
        for event in matches:
            event["available"] = (self.storage_dir / event["clip_rel"]).is_file()
        return matches[:150]

    def _record_desktop_motion(self, cap, cv2, fps):
        policy = MotionRecordingPolicy()
        seg_writer = None
        last_frame = 0.0
        segment_duration_sec = 900.0
        last_cleaning_log_ep = 0.0

        def finish_segment():
            nonlocal seg_writer
            if seg_writer is None:
                return
            try:
                seg_writer.release()
            except Exception:
                pass
            seg_writer = None
            with self._lock:
                if self._active_segment:
                    rel = self._active_segment.get("clip_rel") or ""
                    p_file = self.storage_dir / rel
                    if p_file.is_file() and p_file.stat().st_size > 200:
                        self._save_continuous_index_locked()
                    else:
                        self._continuous_segments = [s for s in self._continuous_segments if s.get("id") != self._active_segment.get("id")]
                    self._active_segment = None

        try:
            while not self._stop_event.is_set() and self._config.get("enabled"):
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                now = time.time()
                if now - last_frame < 1 / fps:
                    continue
                last_frame = now
                image = cv2.resize(frame, (640, 360))
                result = self.process_bgr_frame(image, now_epoch=now)
                mode = policy.mode(
                    now, motion=result.get("motion_for_recording", False),
                    cleaning=result.get("cleaning_detected", False),
                )
                if (not self._config.get("record_to_pc", True)
                    or not self.storage_dir.is_dir()
                    or self.storage_dir.resolve().drive.casefold() != "e:"):
                    finish_segment()
                    continue
                self.cleanup_old_recordings(now_epoch=now)

                if self._active_segment and (now - float(self._active_segment.get("start_epoch") or now)) >= segment_duration_sec:
                    finish_segment()

                if seg_writer is None:
                    if shutil.disk_usage(self.storage_dir).free < 2 * 1024**3:
                        self._last_error = "E: diskinde 2 GB boş alan kalmadığı için kamera kaydı duraklatıldı."
                        continue
                    timestamp = get_turkey_now_str()
                    folder = self._day_folder(timestamp)
                    hhmmss = timestamp[11:19].replace(":", "")
                    name = f"cont_{hhmmss}_{uuid.uuid4().hex[:6]}.webm"
                    candidate = cv2.VideoWriter(str(folder / name), cv2.VideoWriter_fourcc(*"VP80"), fps, (640, 360))
                    if not candidate.isOpened():
                        candidate.release()
                        name = f"cont_{hhmmss}_{uuid.uuid4().hex[:6]}.mp4"
                        candidate = cv2.VideoWriter(str(folder / name), cv2.VideoWriter_fourcc(*"mp4v"), fps, (640, 360))
                    if not candidate.isOpened():
                        candidate.release()
                        self._last_error = "E: diskinde video dosyası açılamadı."
                        continue
                    seg_writer = candidate
                    seg = {
                        "id": uuid.uuid4().hex[:12],
                        "date": folder.name,
                        "clip_rel": f"{folder.name}/{name}",
                        "started_at": timestamp,
                        "ended_at": timestamp,
                        "start_epoch": now,
                        "end_epoch": now,
                        "minutes": {},
                    }
                    with self._lock:
                        self._active_segment = seg
                        self._continuous_segments.append(seg)
                        if self._active_motion_session:
                            self._active_motion_session["clip_rel"] = seg["clip_rel"]
                        self._save_continuous_index_locked()

                seg_writer.write(image)
                ts_now_str = get_turkey_now_str()
                if result.get("motion_for_recording") or result.get("motion"):
                    self._record_segment_minute(now, ts_now_str, motion_score=1.0 if result.get("motion_for_recording") else 0.5)
                if result.get("customer_entries"):
                    self._record_segment_minute(now, ts_now_str, motion_score=1.0, event_tag="entry")
                if result.get("customer_exits"):
                    self._record_segment_minute(now, ts_now_str, motion_score=1.0, event_tag="exit")
                if result.get("pickups"):
                    self._record_segment_minute(now, ts_now_str, motion_score=1.0, event_tag="shelf")
                if mode == "cleaning" and (now - last_cleaning_log_ep) >= 60.0:
                    last_cleaning_log_ep = now
                    c_rel, c_off = self._current_clip_ref(now)
                    self._record_segment_minute(now, ts_now_str, motion_score=1.0, event_tag="cleaning")
                    if c_rel:
                        with self._lock:
                            self._events.append({
                                "id": uuid.uuid4().hex,
                                "mode": "cleaning",
                                "epoch": now,
                                "occurred_at": ts_now_str,
                                "kind": "cleaning_clip",
                                "clip_rel": c_rel,
                                "clip_offset_sec": c_off,
                                "summary": "Süpürge / paspas ile temizlik algılandı",
                            })
                            self._save_events()
        except OSError:
            self._last_error = "E: diski kamera kaydı için kullanılamıyor."
        except Exception as exc:
            logger.exception("Desktop kamera sürekli kayıt döngüsünde hata: %s", exc)
            self._last_error = f"Kamera analiz hatası: {exc}"
        finally:
            finish_segment()

    def _worker_loop(self) -> None:
        try:
            import cv2
        except ImportError:
            self._last_error = "OpenCV (cv2) kurulu değil."
            return

        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|stimeout;7000000"
        pre_buffer: collections.deque = collections.deque(maxlen=25)  # ~5 sn (5 fps)
        writer = None
        writer_until = 0.0
        target_fps = 5.0

        while not self._stop_event.is_set():
            cfg = dict(self._config)
            if not cfg.get("enabled") or not cfg.get("host"):
                break
            # Alt akış (/stream2) öncelikli: GallusVideo veya telefon uygulaması /stream1'i tutsa bile çakışmaz!
            stream_candidates = []
            for sp in (cfg.get("analysis_stream") or "/stream2", cfg.get("record_stream") or "/stream1"):
                if sp not in stream_candidates:
                    stream_candidates.append(sp)
            cap = None
            opened_stream = None
            for sp in stream_candidates:
                try:
                    rtsp_url = build_tapo_rtsp_url(
                        host=cfg["host"],
                        username=cfg.get("username", ""),
                        password=cfg.get("password", ""),
                        rtsp_port=int(cfg.get("rtsp_port") or 554),
                        stream_path=sp,
                    )
                except Exception as exc:
                    self._last_error = str(exc)
                    continue
                c_try = cv2.VideoCapture(rtsp_url, cv2.CAP_FFMPEG)
                if c_try and c_try.isOpened():
                    cap = c_try
                    opened_stream = sp
                    break
                if c_try:
                    try:
                        c_try.release()
                    except Exception:
                        pass

            if not cap or not cap.isOpened():
                self._connected = False
                self._last_error = f"Tapo ({cfg['host']}) RTSP akışı bekleniyor..."
                self._stop_event.wait(8.0)
                continue

            self._connected = True
            self._last_error = None
            last_sample_ts = 0.0

            if self.desktop_recording:
                try:
                    self._record_desktop_motion(cap, cv2, target_fps)
                finally:
                    cap.release()
                    self._connected = False
                self._stop_event.wait(3.0)
                continue

            try:
                while not self._stop_event.is_set() and self._config.get("enabled"):
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        self._connected = False
                        break
                    now_ep = time.time()
                    if (now_ep - last_sample_ts) < (1.0 / target_fps):
                        continue
                    last_sample_ts = now_ep
                    self.cleanup_old_recordings(now_epoch=now_ep)

                    rec_frame = cv2.resize(frame, (640, 360))
                    pre_buffer.append(rec_frame)
                    res = self.process_bgr_frame(rec_frame, now_epoch=now_ep)

                    # Hareket, raf olayı veya alarm algılandığında seçili konuma 3 dakika (180 sn) boyunca yerel MP4 kayıt al
                    rec_dur = float(self._config.get("motion_record_duration_seconds") or 180.0)
                    if self._config.get("record_to_pc", True) and (res["motion"] or res["pickups"] or res["alerts"]):
                        writer_until = max(writer_until, now_ep + rec_dur)
                        if writer is None:
                            now_s = get_turkey_now_str()
                            hhmmss = now_s.split(" ")[1].replace(":", "")[:6] if " " in now_s else "000000"
                            folder = self._day_folder(now_s)
                            clip_name = f"tapo_tc71_{hhmmss}_{uuid.uuid4().hex[:5]}.mp4"
                            clip_path = folder / clip_name
                            fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                            writer = cv2.VideoWriter(str(clip_path), fourcc, target_fps, (640, 360))
                            for bf in pre_buffer:
                                writer.write(bf)
                            rel_clip = f"{folder.name}/{clip_name}"
                            with self._lock:
                                if self._active_motion_session:
                                    self._active_motion_session["clip_rel"] = rel_clip
                                for pk in res["pickups"]:
                                    pk["clip_rel"] = rel_clip
                                self._save_events()

                    if writer is not None:
                        writer.write(rec_frame)
                        if now_ep >= writer_until:
                            try:
                                writer.release()
                            except Exception:
                                pass
                            writer = None
            finally:
                if writer is not None:
                    try:
                        writer.release()
                    except Exception:
                        pass
                    writer = None
                try:
                    cap.release()
                except Exception:
                    pass

            if not self._stop_event.is_set():
                self._stop_event.wait(3.0)
