"""Düşük gecikmeli RTSP kamera akışı okuyucusu ve çoklu kamera yöneticisi."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from app.vision.config import CameraSpec, build_rtsp_url


class RTSPCameraStream:
    """Tek kamera için arka plan okuma thread'i; her zaman yalnızca en güncel kareyi tutar."""

    def __init__(
        self,
        spec: CameraSpec,
        *,
        credentials: Optional[Dict[str, Any]] = None,
        source_override: Optional[str | int | Callable[[], Optional[np.ndarray]]] = None,
        reconnect_delay_sec: float = 3.0,
        target_fps: float = 30.0,
    ) -> None:
        self.spec = spec
        self.credentials = dict(credentials or {})
        self.source_override = source_override
        self.reconnect_delay_sec = max(0.2, float(reconnect_delay_sec))
        self.target_fps = max(1.0, min(60.0, float(target_fps)))

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._latest_frame: Optional[np.ndarray] = None
        self._latest_ts: float = 0.0
        self._connected = False
        self._frames_read = 0
        self._dropped_frames = 0
        self._reconnects = 0
        self._resolution: Optional[Tuple[int, int]] = None
        self._last_error: str = ""
        self._started_at: float = 0.0
        self._fps_window_start: float = 0.0
        self._fps_window_frames: int = 0
        self._capture_fps: float = 0.0

    def _build_sources(self) -> List[str]:
        if isinstance(self.source_override, str):
            return [self.source_override]
        host = str(self.credentials.get("host") or self.spec.host or "").strip()
        if not host:
            return []
        port = int(self.credentials.get("rtsp_port") or self.spec.rtsp_port or 554)
        user = str(self.credentials.get("username") or "")
        password = str(self.credentials.get("password") or "")
        paths: List[str] = []
        for sp in (
            self.credentials.get("analysis_stream") or self.spec.analysis_stream or "/stream2",
            self.credentials.get("record_stream") or self.spec.record_stream or "/stream1",
        ):
            clean = "/" + str(sp).strip().lstrip("/")
            if clean not in paths:
                paths.append(clean)
        return [
            build_rtsp_url(host=host, username=user, password=password, rtsp_port=port, stream_path=p)
            for p in paths
        ]

    def _store_frame(self, frame: np.ndarray, now: float) -> None:
        with self._lock:
            if self._latest_frame is not None:
                self._dropped_frames += 1
            self._latest_frame = frame
            self._latest_ts = now
            self._frames_read += 1
            self._resolution = (int(frame.shape[1]), int(frame.shape[0]))
            self._connected = True
            self._last_error = ""
            if self._fps_window_start <= 0.0:
                self._fps_window_start = now
                self._fps_window_frames = 1
            else:
                self._fps_window_frames += 1
                elapsed = now - self._fps_window_start
                if elapsed >= 0.5:
                    self._capture_fps = round(self._fps_window_frames / elapsed, 2)
                    self._fps_window_start = now
                    self._fps_window_frames = 0

    def _run_callable_source(self, producer: Callable[[], Optional[np.ndarray]]) -> None:
        min_period = 1.0 / self.target_fps
        while not self._stop_event.is_set():
            t0 = time.perf_counter()
            try:
                frame = producer()
            except Exception as exc:
                with self._lock:
                    self._connected = False
                    self._last_error = str(exc)
                self._stop_event.wait(self.reconnect_delay_sec)
                continue
            if frame is not None and isinstance(frame, np.ndarray) and frame.size > 0:
                self._store_frame(frame, time.time())
            else:
                with self._lock:
                    self._connected = False
                self._stop_event.wait(0.05)
                continue
            spent = time.perf_counter() - t0
            if spent < min_period:
                self._stop_event.wait(min_period - spent)

    def _run_cv_source(self) -> None:
        os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;7000000")
        first_connect = True
        while not self._stop_event.is_set():
            cap = None
            if isinstance(self.source_override, int):
                cap = cv2.VideoCapture(self.source_override)
            else:
                sources = self._build_sources()
                if not sources:
                    with self._lock:
                        self._connected = False
                        self._last_error = "Kamera adresi yapılandırılmadı."
                    self._stop_event.wait(self.reconnect_delay_sec)
                    continue
                for url in sources:
                    try:
                        candidate = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
                    except Exception as exc:
                        with self._lock:
                            self._last_error = str(exc)
                        continue
                    if candidate is not None and candidate.isOpened():
                        cap = candidate
                        break
                    if candidate is not None:
                        candidate.release()

            if cap is None or not cap.isOpened():
                with self._lock:
                    self._connected = False
                    self._reconnects += 0 if first_connect else 1
                    self._last_error = f"Kamera ({self.spec.camera_id}) akışı açılamadı."
                first_connect = False
                self._stop_event.wait(self.reconnect_delay_sec)
                continue

            if not first_connect:
                with self._lock:
                    self._reconnects += 1
            first_connect = False
            try:
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            except Exception:
                pass

            try:
                while not self._stop_event.is_set():
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        with self._lock:
                            self._connected = False
                            self._last_error = f"Kamera ({self.spec.camera_id}) kare okuma kesildi."
                        break
                    self._store_frame(frame, time.time())
            finally:
                cap.release()

            if not self._stop_event.is_set():
                self._stop_event.wait(self.reconnect_delay_sec)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._started_at = time.time()
        target = (
            (lambda: self._run_callable_source(self.source_override))
            if callable(self.source_override)
            else self._run_cv_source
        )
        self._thread = threading.Thread(
            target=target,
            name=f"VisionCam-{self.spec.camera_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        with self._lock:
            self._connected = False

    def get_latest_frame(self) -> Tuple[Optional[np.ndarray], float]:
        with self._lock:
            if self._latest_frame is None:
                return None, 0.0
            frame = self._latest_frame
            ts = self._latest_ts
            self._latest_frame = None
            return frame, ts

    def peek_latest_frame(self) -> Tuple[Optional[np.ndarray], float]:
        with self._lock:
            if self._latest_frame is None:
                return None, 0.0
            return self._latest_frame.copy(), self._latest_ts

    def get_stats(self) -> Dict[str, Any]:
        with self._lock:
            elapsed = max(0.001, time.time() - self._started_at) if self._started_at else 0.0
            avg_fps = round(self._frames_read / elapsed, 2) if self._started_at else 0.0
            return {
                "camera_id": self.spec.camera_id,
                "name": self.spec.name,
                "location": self.spec.location,
                "connected": self._connected,
                "capture_fps": self._capture_fps or avg_fps,
                "avg_fps": avg_fps,
                "frames_read": self._frames_read,
                "dropped_frames": self._dropped_frames,
                "reconnects": self._reconnects,
                "resolution": list(self._resolution) if self._resolution else None,
                "last_frame_ts": self._latest_ts,
                "last_error": self._last_error,
            }


class CameraManager:
    """1 veya N adet kamerayı tek arayüzden yöneten çoklu kamera kontrolcüsü."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._streams: Dict[str, RTSPCameraStream] = {}

    def add_camera(
        self,
        spec: CameraSpec,
        *,
        credentials: Optional[Dict[str, Any]] = None,
        source_override: Optional[str | int | Callable[[], Optional[np.ndarray]]] = None,
        auto_start: bool = False,
        target_fps: float = 30.0,
    ) -> RTSPCameraStream:
        with self._lock:
            existing = self._streams.get(spec.camera_id)
            if existing is not None:
                existing.stop()
            stream = RTSPCameraStream(
                spec,
                credentials=credentials,
                source_override=source_override,
                target_fps=target_fps,
            )
            self._streams[spec.camera_id] = stream
            if auto_start and spec.enabled:
                stream.start()
            return stream

    def remove_camera(self, camera_id: str) -> bool:
        with self._lock:
            stream = self._streams.pop(camera_id, None)
        if stream is None:
            return False
        stream.stop()
        return True

    def start_all(self) -> None:
        with self._lock:
            streams = list(self._streams.values())
        for s in streams:
            if s.spec.enabled:
                s.start()

    def stop_all(self) -> None:
        with self._lock:
            streams = list(self._streams.values())
        for s in streams:
            s.stop()

    def get_frame(self, camera_id: str) -> Tuple[Optional[np.ndarray], float]:
        with self._lock:
            stream = self._streams.get(camera_id)
        if stream is None:
            return None, 0.0
        return stream.get_latest_frame()

    def get_all_stats(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            items = list(self._streams.items())
        return {cid: stream.get_stats() for cid, stream in items}
