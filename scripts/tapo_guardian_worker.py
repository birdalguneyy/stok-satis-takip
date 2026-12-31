"""Electron Masaüstü Uygulaması için Yerel Tapo TC71 Guardian Sidecar Sunucusu (127.0.0.1).

Render bulut sunucusu mağazanın yerel Wi-Fi ağındaki (192.168.x.x) Tapo TC71 kamerasına erişemeyeceği
ve video dosyalarını mağaza bilgisayarına kaydedemeyeceği için, Electron masaüstü uygulaması bu hafif
yerel Python işçisini sadece 127.0.0.1 (loopback) üzerinde çalıştırır. Hırsızlık/fişsiz çıkış uyarısı
oluştuğunda stdout üzerinden JSON satırı yayar ve Electron bildirim kuyruğuna iletir.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.services.tapo_camera_service import TapoGuardianEngine  # noqa: E402


def machine_seal(data: bytes, *, decrypt: bool = False) -> bytes:
    """Protect the camera login at Windows machine scope using DPAPI."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    source = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    incoming, outgoing = Blob(len(data), source), Blob()
    crypt32 = ctypes.WinDLL("Crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("Kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    success = operation(ctypes.byref(incoming), None, None, None, None,
                        1 if decrypt else 5, ctypes.byref(outgoing))
    if not success:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(outgoing.data, outgoing.length)
    finally:
        kernel32.LocalFree(outgoing.data)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18429)
    parser.add_argument("--storage-dir", type=str, default="")
    args = parser.parse_args()

    storage_dir = Path(args.storage_dir or r"E:\MamaVideo\GallusCamera").resolve()
    if storage_dir.drive.casefold() != "e:" or not Path(storage_dir.anchor).is_dir():
        parser.error("Kamera kaydı için E: diski gerekli.")

    def _emit_alert(alert_ev: dict) -> None:
        try:
            sys.stdout.write("TAPO_ALERT_JSON:" + json.dumps(alert_ev, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        except Exception:
            pass

    engine = TapoGuardianEngine(storage_dir=storage_dir, on_theft_alert=_emit_alert, desktop_recording=True)
    access_path = storage_dir / "camera_access.dpapi"
    access_keys = ("host", "rtsp_port", "username", "password", "record_stream", "analysis_stream")
    bag_dataset_holder: dict = {"mgr": None}

    def _get_bag_dataset():
        if bag_dataset_holder["mgr"] is None:
            try:
                from app.vision.bag_dataset import BagDatasetManager
                bag_dataset_holder["mgr"] = BagDatasetManager()
            except Exception:
                return None
        return bag_dataset_holder["mgr"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *log_args) -> None:
            return

        def _send_json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                return {}

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            p = parsed.path
            qs = parse_qs(parsed.query)
            if p == "/health":
                self._send_json(200, {"ok": True, **engine.get_status(), "shared_camera_ready": access_path.is_file()})
                return
            if p == "/api/camera/status":
                self._send_json(200, engine.get_status())
                return
            if p == "/api/camera/stats":
                dt = (qs.get("date") or [""])[0] or None
                self._send_json(200, engine.get_daily_stats(date_filter=dt))
                return
            if p == "/api/camera/staff":
                self._send_json(200, {"ok": True, "staff": engine.list_staff()})
                return
            if p == "/api/camera/customer-profiles":
                lim = int((qs.get("limit") or ["80"])[0])
                self._send_json(200, {"ok": True, "profiles": engine.list_customer_profiles(limit=lim)})
                return
            if p == "/api/camera/top-customers":
                lim = int((qs.get("limit") or ["20"])[0])
                self._send_json(200, {"ok": True, "top_customers": engine.list_top_customers(limit=lim)})
                return
            if p == "/api/camera/pos-prompts":
                inc = str((qs.get("all") or ["0"])[0]) == "1"
                st = engine.get_daily_stats()
                self._send_json(200, {
                    "ok": True,
                    "prompts": engine.get_pos_prompts(include_resolved=inc),
                    "stats": st,
                    "continuous_alarm_active": bool(st.get("continuous_alarm_active")),
                    "continuous_alarm_reason": st.get("continuous_alarm_reason") or "",
                })
                return
            if p == "/api/camera/cleaning":
                date = (qs.get("date") or [None])[0]
                self._send_json(200, {"ok": True, "clips": engine.list_cleaning_clips(date_filter=date)})
                return
            if p == "/api/camera/activity":
                date = (qs.get("date") or [None])[0] or None
                kind = (qs.get("kind") or ["all"])[0] or "all"
                self._send_json(200, engine.get_activity_timeline(date_filter=date, kind=kind))
                return
            if p == "/api/camera/recordings":
                date = (qs.get("date") or [None])[0] or None
                self._send_json(200, engine.list_continuous_recordings(date_filter=date))
                return
            if p == "/api/camera/sale-evidence":
                sid = (qs.get("sale_id") or [None])[0] or None
                rno = (qs.get("receipt_no") or [None])[0] or None
                sat = (qs.get("sold_at") or [None])[0] or None
                self._send_json(200, engine.find_sale_evidence(sale_id=sid, receipt_no=rno, sold_at=sat))
                return
            if p == "/api/camera/bag-dataset/summary":
                mgr = _get_bag_dataset()
                if mgr is None:
                    self._send_json(503, {"ok": False, "message": "Poşet veri seti yöneticisi kullanılamıyor."})
                    return
                self._send_json(200, {"ok": True, "summary": mgr.get_summary(), "pending": mgr.list_pending(limit=60)})
                return
            if p.startswith("/api/camera/bag-dataset/image/"):
                mgr = _get_bag_dataset()
                cid = p[len("/api/camera/bag-dataset/image/"):].strip()
                img_path = mgr.get_preview_path(cid) if mgr is not None else None
                if not img_path:
                    self._send_json(404, {"ok": False, "message": "Aday görsel bulunamadı."})
                    return
                data = img_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            if p == "/api/camera/events":
                lim = int((qs.get("limit") or ["60"])[0])
                dt = (qs.get("date") or [""])[0] or None
                self._send_json(200, {"ok": True, "events": engine.list_events(limit=lim, date_filter=dt), "status": engine.get_status()})
                return
            if p == "/api/camera/snapshot":
                jpg = engine.get_latest_snapshot()
                if not jpg:
                    self._send_json(404, {"ok": False, "message": "Henüz kamera görüntüsü alınamadı."})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(jpg)
                return
            if p.startswith("/api/camera/media/"):
                from urllib.parse import unquote
                rel = unquote(p[len("/api/camera/media/"):]).lstrip("/")
                safe_target = (engine.storage_dir / rel).resolve()
                if not safe_target.is_relative_to(engine.storage_dir.resolve()) or not safe_target.is_file():
                    self._send_json(404, {"ok": False, "message": "Kayıt dosyası bulunamadı."})
                    return
                file_size = safe_target.stat().st_size
                mime, _ = mimetypes.guess_type(str(safe_target))
                content_type = mime or "application/octet-stream"
                range_hdr = self.headers.get("Range")
                start_byte, end_byte = 0, max(0, file_size - 1)
                is_partial = False
                if range_hdr and range_hdr.startswith("bytes=") and file_size > 0:
                    spec = range_hdr[6:].split(",")[0].strip()
                    parts = spec.split("-", 1)
                    try:
                        if parts[0]:
                            start_byte = max(0, min(file_size - 1, int(parts[0])))
                            end_byte = max(start_byte, min(file_size - 1, int(parts[1]))) if (len(parts) > 1 and parts[1]) else (file_size - 1)
                        elif len(parts) > 1 and parts[1]:
                            suffix = max(1, int(parts[1]))
                            start_byte = max(0, file_size - suffix)
                            end_byte = file_size - 1
                        is_partial = True
                    except ValueError:
                        is_partial = False
                length_to_send = max(0, (end_byte - start_byte) + 1) if file_size > 0 else 0
                self.send_response(206 if is_partial else 200)
                self.send_header("Content-Type", content_type)
                self.send_header("Accept-Ranges", "bytes")
                if is_partial:
                    self.send_header("Content-Range", f"bytes {start_byte}-{end_byte}/{file_size}")
                self.send_header("Content-Length", str(length_to_send))
                self.end_headers()
                if length_to_send > 0:
                    try:
                        with safe_target.open("rb") as source:
                            source.seek(start_byte)
                            remaining = length_to_send
                            while remaining > 0:
                                chunk = source.read(min(65536, remaining))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                return
            self._send_json(404, {"ok": False, "message": "Not Found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            p = parsed.path
            body = self._read_json()
            if p == "/api/camera/config":
                if body.pop("forget_shared_credentials", False) is True:
                    try:
                        access_path.unlink(missing_ok=True)
                    except OSError:
                        self._send_json(500, {"ok": False, "message": "Paylaşılan kamera hesabı kaldırılamadı."})
                        return
                    body.update(enabled=False)
                ok, msg, cfg = engine.update_config(body)
                if ok and body.get("password") and body.get("host"):
                    try:
                        with engine._lock:
                            credentials = {key: engine._config.get(key) for key in access_keys}
                            pending = access_path.with_suffix(".tmp")
                            pending.write_bytes(machine_seal(json.dumps(credentials).encode("utf-8")))
                            pending.replace(access_path)
                    except OSError:
                        self._send_json(500, {"ok": False, "message": "Paylaşılan Windows kamera ayarı kaydedilemedi."})
                        return
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "config": cfg, "status": engine.get_status()})
                return
            if p == "/api/camera/test":
                ok, msg, jpg = engine.test_connection_and_snapshot(body)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "has_snapshot": bool(jpg), "status": engine.get_status()})
                return
            if p == "/api/camera/notify-sale":
                res = engine.notify_sale(
                    sale_id=body.get("sale_id") or "POS",
                    receipt_no=body.get("receipt_no"),
                    customer_name=body.get("customer_name"),
                    total_amount=float(body.get("total_amount") or 0.0),
                    payment_method=str(body.get("payment_method") or "nakit"),
                    items_summary=str(body.get("items_summary") or ""),
                    sold_at=body.get("sold_at"),
                )
                self._send_json(200, res)
                return
            if p == "/api/camera/recalibrate":
                self._send_json(200, engine.recalibrate_ptz())
                return
            if p == "/api/camera/auto-discover":
                self._send_json(200, engine.discover_scene_now())
                return
            if p == "/api/camera/alarm/stop":
                res = engine.stop_continuous_alarm(resolved_by=str(body.get("resolved_by") or "Çalışan"))
                self._send_json(200, res)
                return
            if p == "/api/camera/clean-reference":
                self._send_json(200, engine.capture_clean_reference())
                return
            if p == "/api/camera/staff/rename":
                res = engine.rename_staff(
                    staff_id=str(body.get("staff_id") or ""),
                    new_name=str(body.get("name") or body.get("new_name") or ""),
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return
            if p == "/api/camera/screenshot":
                ss = engine.capture_evidence_screenshots(
                    label=str(body.get("label") or "MANUEL SS"),
                    customer_label=str(body.get("customer_label") or "Kasiyer Kaydi"),
                    shelf_name=str(body.get("shelf_name") or "Magaza"),
                )
                self._send_json(200, {"ok": bool(ss.get("annotated_rel")), **ss})
                return
            if p == "/api/camera/pos-prompts/resolve":
                res = engine.resolve_pos_prompt(
                    prompt_id=str(body.get("prompt_id") or ""),
                    decision=str(body.get("decision") or "dismiss"),
                    note=str(body.get("note") or ""),
                )
                self._send_json(200 if res.get("ok") else 404, res)
                return
            if p == "/api/camera/bag-dataset/capture":
                mgr = _get_bag_dataset()
                if mgr is None:
                    self._send_json(503, {"ok": False, "message": "Poşet veri seti yöneticisi kullanılamıyor."})
                    return
                jpg = engine.get_latest_snapshot()
                if not jpg:
                    self._send_json(400, {"ok": False, "message": "Canlı kamera görüntüsü bulunamadı."})
                    return
                try:
                    import cv2
                    import numpy as np
                    frame = cv2.imdecode(np.frombuffer(jpg, dtype=np.uint8), cv2.IMREAD_COLOR)
                    if frame is None:
                        raise ValueError("Kare çözülemedi")
                    h, w = frame.shape[:2]
                    boxes = body.get("boxes") if isinstance(body.get("boxes"), list) else []
                    if not boxes:
                        from app.vision.bag_tracker import detect_plastic_bags_near_person
                        found = detect_plastic_bags_near_person(frame, (0, 0, w, h))
                        boxes = [{"bbox": list(b.bbox), "label": b.label, "confidence": b.confidence} for b in found]
                    item = mgr.add_candidate(frame, boxes, source="manual_capture")
                    self._send_json(200, {"ok": True, "candidate": item, "summary": mgr.get_summary()})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "message": str(exc)})
                return
            if p == "/api/camera/bag-dataset/review":
                mgr = _get_bag_dataset()
                if mgr is None:
                    self._send_json(503, {"ok": False, "message": "Poşet veri seti yöneticisi kullanılamıyor."})
                    return
                res = mgr.review_candidate(
                    str(body.get("candidate_id") or ""),
                    str(body.get("decision") or ""),
                    custom_boxes=body.get("boxes") if isinstance(body.get("boxes"), list) else None,
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return
            if p == "/api/camera/bag-dataset/train":
                mgr = _get_bag_dataset()
                if mgr is None:
                    self._send_json(503, {"ok": False, "message": "Poşet veri seti yöneticisi kullanılamıyor."})
                    return
                res = mgr.start_finetune_async(
                    epochs=max(5, min(150, int(body.get("epochs") or 40))),
                    force=bool(body.get("force", False)),
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return
            if p == "/api/camera/beep-test":
                from app.services.tapo_camera_service import trigger_bip_bip_alarm
                cnt = max(1, min(3, int(body.get("repeat") or 2)))
                ok = trigger_bip_bip_alarm(repeat=cnt)
                self._send_json(200, {"ok": ok, "repeat": cnt, "message": f"{cnt}x Bip alarm testi tetiklendi."})
                return
            if p == "/api/camera/system-opened":
                ev = engine.record_system_opened(
                    opened_at=body.get("opened_at"),
                    device_name=str(body.get("device_name") or "Mağaza PC"),
                )
                self._send_json(200, {"ok": True, "event": ev})
                return
            if p == "/api/camera/staff/capture":
                name = str(body.get("name") or "").strip()
                role = str(body.get("role") or "personel").strip()
                staff_id = str(body.get("staff_id") or "").strip() or None
                ok, msg, prof = engine.capture_staff_sample_from_live(name=name, role=role, staff_id=staff_id)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "staff": prof})
                return
            if p == "/api/camera/staff":
                import base64
                name = str(body.get("name") or "").strip()
                role = str(body.get("role") or "personel").strip()
                staff_id = str(body.get("staff_id") or "").strip() or None
                source = str(body.get("source") or "").strip().lower()
                profile_type = str(body.get("profile_type") or "staff").strip().lower()
                if profile_type not in ("staff", "guest", "customer"):
                    profile_type = "staff"
                if not name:
                    self._send_json(400, {"ok": False, "message": "İsim gerekli."})
                    return
                if body.get("track_id") is not None:
                    ok, msg, prof = engine.enroll_staff_from_track(name=name, track_id=int(body["track_id"]), role=role)
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "staff": prof})
                    return
                if body.get("image_base64"):
                    try:
                        raw_b = base64.b64decode(str(body["image_base64"]).split(",")[-1])
                        if source == "webcam":
                            ok, msg, prof = engine.enroll_person_face_from_jpeg(
                                name=name,
                                jpeg_bytes=raw_b,
                                profile_type=profile_type,
                                role=role,
                                staff_id=staff_id,
                            )
                            self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "staff": prof})
                            return
                        if profile_type == "staff":
                            ok, msg, prof = engine.enroll_staff_from_jpeg(
                                name=name,
                                jpeg_bytes=raw_b,
                                role=role,
                                staff_id=staff_id,
                            )
                            face_res = None
                            if ok and prof is not None:
                                f_ok, f_msg, f_prof = engine.enroll_person_face_from_jpeg(
                                    name=name,
                                    jpeg_bytes=raw_b,
                                    profile_type="staff",
                                    role=role,
                                    staff_id=prof.get("id"),
                                )
                                face_res = {
                                    "face_enrolled": f_ok,
                                    "face_message": f_msg,
                                    "face_poses_stored": (f_prof or {}).get("face_poses_stored", 0),
                                }
                                if f_ok:
                                    prof["face_enrolled"] = True
                                    prof["face_poses_stored"] = face_res["face_poses_stored"]
                            self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "staff": prof, **(face_res or {})})
                            return
                        ok, msg, prof = engine.enroll_person_face_from_jpeg(
                            name=name,
                            jpeg_bytes=raw_b,
                            profile_type=profile_type,
                            role=role,
                            staff_id=staff_id,
                        )
                        self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "staff": prof})
                        return
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "message": f"Görsel okunamadı: {exc}"})
                        return
                jpg = engine.get_latest_snapshot()
                if not jpg:
                    self._send_json(400, {"ok": False, "message": "Kayıt için canlı kamera görüntüsü veya image_base64 gerekli."})
                    return
                ok, msg, prof = engine.enroll_staff_from_jpeg(name=name, jpeg_bytes=jpg, role=role, staff_id=staff_id)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "staff": prof})
                return
            if p == "/api/camera/simulate-shelf-event":
                # Test / Doğrulama amaçlı manuel raf alımı veya müşteri çıkışı tetikleyici
                act = str(body.get("action") or "pickup")
                if act == "pickup":
                    ev = engine.register_shelf_depletion(
                        shelf_id=str(body.get("shelf_id") or "raf-mama-ana"),
                        shelf_name=str(body.get("shelf_name") or "Ana Mama & Ürün Rafı"),
                        depletion_score=float(body.get("depletion_score") or 24.5),
                    )
                    self._send_json(200, {"ok": True, "event": ev})
                    return
                if act == "exit":
                    cnt = engine.register_customer_exit()
                    self._send_json(200, {"ok": True, "transitioned": cnt})
                    return
                if act == "unpaid_exit":
                    ev = engine.trigger_unpaid_exit_alarm(
                        reason=str(body.get("reason") or "Test fişsiz çıkış"),
                        carrying_bag=bool(body.get("carrying_bag", True)),
                    )
                    self._send_json(200, {"ok": True, "event": ev})
                    return
                if act == "stolen":
                    ev = engine.trigger_product_stolen_alarm(
                        reason=str(body.get("reason") or "Raftan alınan ürün ödemesiz çıkarıldı"),
                        shelf_name=str(body.get("shelf_name") or "Ana Mama & Ürün Rafı"),
                    )
                    self._send_json(200, {"ok": True, "event": ev})
                    return
            self._send_json(404, {"ok": False, "message": "Not Found"})

        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            p = parsed.path
            if p.startswith("/api/camera/staff/"):
                staff_id = p[len("/api/camera/staff/"):].strip()
                deleted = engine.delete_staff(staff_id)
                self._send_json(200 if deleted else 404, {"ok": deleted})
                return
            self._send_json(404, {"ok": False, "message": "Not Found"})

    class SingleWorkerHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = False

    try:
        srv = SingleWorkerHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError:
        sys.stdout.write(f"TAPO_WORKER_ALREADY_RUNNING:{args.port}\n")
        sys.stdout.flush()
        return
    if access_path.is_file():
        try:
            access = json.loads(machine_seal(access_path.read_bytes(), decrypt=True))
            if access.get("host") and access.get("password"):
                patch = {key: access[key] for key in access_keys if key in access}
                patch["enabled"] = True
                engine.update_config(patch)
        except (OSError, ValueError):
            engine._last_error = "Paylaşılan kamera hesabı açılamadı. Kamera ayarlarını yeniden kaydedin."
    sys.stdout.write(f"TAPO_WORKER_READY:{args.port}\n")
    sys.stdout.flush()
    srv.serve_forever()


if __name__ == "__main__":
    main()
