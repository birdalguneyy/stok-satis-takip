from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from app.services.tapo_camera_service import TapoGuardianEngine
from app.services.vision_pipeline import (
    AutoSceneLayoutDetector,
    CustomerProfileBank,
    PTZZoneTracker,
    PersonAndBagTracker,
    StaffReIDBank,
    analyze_cleaning_tool_near_person,
    assess_frame_quality,
    configure_hardware_acceleration,
    detect_bags_in_frame,
    detect_broom_or_mop_near_person,
    extract_person_embedding,
)


def _make_person_crop(bgr_top, bgr_bottom):
    img = np.zeros((100, 50, 3), dtype=np.uint8)
    img[:50, :] = bgr_top
    img[50:, :] = bgr_bottom
    return img


class TapoGuardianV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="tapo_v2_test_"))
        self.alerts = []
        self.engine = TapoGuardianEngine(
            storage_dir=self.tmpdir,
            on_theft_alert=lambda ev: self.alerts.append(ev),
        )
        # Keep unit tests silent
        self.engine.update_config({"audible_alarm_enabled": False})

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_hardware_accel_info(self) -> None:
        info = configure_hardware_acceleration()
        self.assertIn("opencv_version", info)
        self.assertIn(info["backend"], ("cpu", "opencl", "cuda"))

    def test_staff_reid_enroll_match_and_persist(self) -> None:
        staff_crop = _make_person_crop((20, 180, 20), (40, 40, 40))  # green shirt, dark pants
        other_crop = _make_person_crop((200, 20, 20), (220, 220, 220))  # blue shirt, light pants

        ok, msg, prof = self.engine.enroll_staff_from_bgr(name="Ahmet", crop_bgr=staff_crop, role="kasiyer")
        self.assertTrue(ok, msg)
        self.assertIsNotNone(prof)

        # Reload bank from disk
        bank2 = StaffReIDBank(self.tmpdir / "staff_profiles.json", similarity_threshold=0.80)
        emb_same = extract_person_embedding(_make_person_crop((22, 175, 22), (42, 42, 42)))
        emb_diff = extract_person_embedding(other_crop)

        m_same, s_same = bank2.match(emb_same, auto_adapt=False)
        m_diff, s_diff = bank2.match(emb_diff, auto_adapt=False)

        self.assertIsNotNone(m_same)
        self.assertEqual(m_same["name"], "Ahmet")
        self.assertGreater(s_same, 0.85)
        self.assertIsNone(m_diff)
        self.assertLess(s_diff, 0.80)

        self.assertTrue(self.engine.delete_staff(prof["id"]))
        self.assertEqual(len(self.engine.list_staff()), 0)

    def test_ptz_tracker_detects_pan_and_transforms_zone(self) -> None:
        rng = np.random.default_rng(42)
        base = rng.integers(30, 220, size=(180, 320), dtype=np.uint8)
        tracker = PTZZoneTracker(pan_shift_px_threshold=4.0)

        st0 = tracker.update(base, now_epoch=1.0)
        self.assertFalse(st0["is_panning"])

        # Shift scene by 20 px right to simulate camera pan
        shifted = np.roll(base, shift=20, axis=1)
        st1 = tracker.update(shifted, now_epoch=1.2)
        self.assertTrue(st1["is_panning"])

        # Settle for 3 frames
        for i in range(3):
            st_settle = tracker.update(shifted, now_epoch=1.4 + i * 0.2)
        self.assertFalse(st_settle["is_panning"])

        zone = {"id": "raf-1", "x": 0.10, "y": 0.20, "w": 0.30, "h": 0.40}
        adj = tracker.transform_zone(zone, 320, 180)
        self.assertGreater(adj["x"], zone["x"])

    def test_bag_detection_finds_white_bag(self) -> None:
        frame = np.full((180, 320, 3), 40, dtype=np.uint8)
        # Draw a bright white shopping bag rectangle
        frame[80:115, 120:148] = (240, 240, 240)
        bags = detect_bags_in_frame(frame)
        self.assertGreaterEqual(len(bags), 1)

    def test_system_opened_notification(self) -> None:
        ev = self.engine.record_system_opened(opened_at="2026-12-19 08:45:12", device_name="Kasa PC")
        self.assertEqual(ev["kind"], "system_started")
        self.assertIn("08:45", ev["summary"])
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(self.alerts[0]["kind"], "system_started")

    def test_unpaid_exit_alarm_and_sale_matching(self) -> None:
        # 1) Unpaid exit triggers alarm event & callback
        al = self.engine.trigger_unpaid_exit_alarm(
            reason="Test fişsiz çıkış",
            carrying_bag=True,
            shelf_ids=["raf-mama-ana"],
            now_epoch=1000.0,
        )
        self.assertEqual(al["kind"], "unpaid_exit_alarm")
        self.assertTrue(any(a["kind"] == "unpaid_exit_alarm" for a in self.alerts))

        # 2) Shelf pickup matched accurately by sale
        self.engine.register_shelf_depletion(
            shelf_id="raf-mama-ana",
            shelf_name="Ana Raf",
            depletion_score=22.0,
            now_epoch=1010.0,
        )
        res = self.engine.notify_sale(
            sale_id=99,
            receipt_no="FIS-99",
            customer_name="Ayşe Yılmaz",
            total_amount=450.0,
            items_summary="Kedi Maması 2kg x1",
            now_epoch=1050.0,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["matched_pickups"], 1)

        stats = self.engine.get_daily_stats()
        self.assertGreaterEqual(stats["unpaid_alarms"], 1)
        self.assertGreaterEqual(stats["matched_sales"], 1)
        self.assertGreaterEqual(stats["shelf_pickups"], 1)

    def test_cleanup_old_recordings(self) -> None:
        old_dir = self.tmpdir / "2020-01-01"
        new_dir = self.tmpdir / "2026-12-19"
        old_dir.mkdir(parents=True, exist_ok=True)
        new_dir.mkdir(parents=True, exist_ok=True)
        (old_dir / "old.jpg").write_bytes(b"x")
        (new_dir / "new.jpg").write_bytes(b"y")

        removed = self.engine.cleanup_old_recordings(now_epoch=9999999999.0)
        self.assertGreaterEqual(removed, 1)
        self.assertFalse(old_dir.exists())
        self.assertTrue(new_dir.exists())

    def test_config_persists_new_zones_and_flags(self) -> None:
        ok, _, cfg = self.engine.update_config({
            "outside_zone": {"id": "dis", "name": "Dış Kısım", "x": 0.80, "y": 0.10, "w": 0.20, "h": 0.80},
            "floor_zone": {"id": "zemin", "name": "Zemin", "x": 0.05, "y": 0.60, "w": 0.60, "h": 0.35},
            "ptz_auto_update_enabled": True,
            "bag_tracking_enabled": True,
            "door_line_x": 0.72,
            "outside_side": "right",
        })
        self.assertTrue(ok)
        self.assertEqual(cfg["outside_zone"]["name"], "Dış Kısım")
        self.assertEqual(cfg["floor_zone"]["name"], "Zemin")
        self.assertAlmostEqual(cfg["door_line_x"], 0.72, places=2)

    def test_auto_scene_layout_products_and_cleaning(self) -> None:
        scene = np.full((180, 320, 3), 65, dtype=np.uint8)
        # Left side: textured shelf with distinct product boxes
        for r in range(25, 105, 26):
            for c in range(20, 150, 28):
                scene[r:r + 20, c:c + 20] = (210, 140, 40)
        # Right side: bright vertical doorway portal
        scene[15:160, 250:305] = (235, 235, 235)
        scene[15:160, 248:251] = (10, 10, 10)
        # Lower center: smooth walkable floor
        scene[118:176, 20:220] = (90, 90, 90)

        det = AutoSceneLayoutDetector()
        layout = det.discover_layout(scene, now_epoch=100.0, force=True)
        self.assertIsNotNone(layout["door_zone"])
        self.assertIsNotNone(layout["floor_zone"])
        self.assertGreaterEqual(len(layout["table_zones"]), 1)
        self.assertGreaterEqual(len(layout["shelf_zones"]), 1)
        self.assertGreaterEqual(layout["detected_products_count"], 1)

        # Remove a product box from the shelf -> should be detected as taken
        prod0 = layout["detected_products"][0]
        x1 = int(prod0["x"] * 320)
        y1 = int(prod0["y"] * 180)
        x2 = x1 + max(8, int(prod0["w"] * 320))
        y2 = y1 + max(8, int(prod0["h"] * 180))
        scene_after = scene.copy()
        scene_after[y1:y2, x1:x2] = (20, 20, 20)
        # Add checkerboard pattern absence/contrast change
        scene_after[y1:min(180, y1 + 4), x1:x2] = (250, 250, 250)
        taken = det.check_stolen_or_taken_products(scene_after, active_person_boxes=[], depletion_threshold=10.0)
        self.assertGreaterEqual(len(taken), 1)

        # Cleaning activity on floor
        import cv2
        g1 = cv2.cvtColor(scene, cv2.COLOR_BGR2GRAY)
        g2 = g1.copy()
        g2[125:168, 40:180] = 170
        det.update_cleaning_activity(g1, timestamp_str="2026-12-19 10:00:00")
        clean_res = det.update_cleaning_activity(g2, timestamp_str="2026-12-19 10:00:02")
        self.assertGreater(clean_res["floor_cleaning_score"], 0.0)

    def test_customer_profile_creation_and_receipt_linking(self) -> None:
        bank = CustomerProfileBank(self.tmpdir / "customer_profiles.json", similarity_threshold=0.78)
        emb1 = extract_person_embedding(_make_person_crop((180, 40, 40), (30, 30, 120)))
        p1 = bank.identify_or_create(emb1, timestamp="2026-12-19 12:00:00")
        self.assertEqual(p1["id"], "CUST-0001")

        # Same customer returns -> matches CUST-0001 instead of creating duplicate
        p1_again = bank.identify_or_create(emb1, timestamp="2026-12-19 12:05:00")
        self.assertEqual(p1_again["id"], "CUST-0001")

        linked = bank.link_sale("CUST-0001", {
            "sale_id": 501,
            "receipt_no": "FIS-501",
            "customer_name": "Mehmet Kaya",
            "total_amount": 780.0,
            "payment_method": "kart",
            "items_summary": "Köpek Maması 15kg x1",
            "sold_at": "2026-12-19 12:06:00",
        })
        self.assertIsNotNone(linked)
        self.assertEqual(linked["crm_customer_name"], "Mehmet Kaya")
        self.assertEqual(linked["receipt_count"], 1)
        self.assertAlmostEqual(linked["total_spent"], 780.0)

    def test_three_tier_alarms_pos_prompts_and_employee_escalation(self) -> None:
        # Tier 1: Pre-exit shelf reach -> silent POS cashier warning (no false beep)
        warn_p = self.engine.trigger_pre_exit_shelf_beep(
            reason="Rafa el uzattı ve ürün almadı",
            customer_profile_id="CUST-0001",
            customer_label="Müşteri #1",
            shelf_ids=["oto-raf-1"],
            track_id=7,
            now_epoch=2000.0,
        )
        self.assertEqual(warn_p["beep_count"], 0)
        self.assertEqual(warn_p["kind"], "pos_cashier_warning")
        self.assertGreaterEqual(len(self.engine.get_pos_prompts()), 1)

        # No-purchase exit prompt + cashier confirming 'confirmed_no_purchase'
        with self.engine._lock:
            ask_p = self.engine._push_pos_prompt_locked({
                "id": "pos_ask_test1",
                "kind": "no_purchase_exit_prompt",
                "severity": "info",
                "beep_count": 0,
                "occurred_at": "2026-12-19 12:10:00",
                "epoch": 2010.0,
                "customer_profile_id": "CUST-0001",
                "customer_label": "Müşteri #1",
                "resolved": False,
                "title": "Müşteri Çıkış Doğrulaması",
                "question": "Müşteri bir şey almadan çıktı, doğru mu?",
            })
        res_ok = self.engine.resolve_pos_prompt(prompt_id=ask_p["id"], decision="confirmed_no_purchase", now_epoch=2015.0)
        self.assertTrue(res_ok["ok"])

        # Tier 2 -> Tier 3 escalation when employee does NOT stop customer within deadline
        with self.engine._lock:
            self.engine._pending_interventions.append({
                "id": "iv_test_1",
                "epoch": 2020.0,
                "deadline_epoch": 2045.0,
                "customer_profile_id": "CUST-0001",
                "customer_label": "Müşteri #1",
                "shelf_name": "Otomatik Raf Reyonu 1",
                "snapshot_rel": None,
                "status": "waiting_employee",
            })
        escalated = self.engine.evaluate_pending_pickups(now_epoch=2050.0)
        self.assertTrue(any(ev.get("kind") == "product_stolen_alarm" and ev.get("beep_count") == 3 for ev in escalated))
        self.assertTrue(any(a.get("kind") == "product_stolen_alarm" for a in self.alerts))
        # Continuous alarm should now be active until stopped!
        self.assertTrue(self.engine.get_status()["continuous_alarm_active"])
        stop_res = self.engine.stop_continuous_alarm(resolved_by="Test")
        self.assertTrue(stop_res["was_active"])
        self.assertFalse(self.engine.get_status()["continuous_alarm_active"])

    def test_v120_evidence_ss_top_customers_3min_rec_and_cleanliness(self) -> None:
        # 1) Default 3-minute (180s) motion recording
        self.assertAlmostEqual(self.engine.get_status()["motion_record_duration_seconds"], 180.0)

        # 2) HD Evidence SS + person crop
        frame = np.full((360, 640, 3), 110, dtype=np.uint8)
        frame[80:260, 200:340] = (40, 170, 220)
        self.engine.process_bgr_frame(frame, now_epoch=3000.0)
        ss = self.engine.capture_evidence_screenshots(
            label="HIRSIZLIK TEST",
            customer_label="CUST-0001",
            shelf_name="Ana Raf",
            person_box=(100, 40, 70, 90),
        )
        self.assertIsNotNone(ss["annotated_rel"])
        self.assertIsNotNone(ss["person_crop_rel"])
        self.assertTrue((self.engine.storage_dir / ss["annotated_rel"]).is_file())
        self.assertTrue((self.engine.storage_dir / ss["person_crop_rel"]).is_file())

        # 3) Multi-pose staff memory + thumbnail saved
        ok1, _, p1 = self.engine.enroll_staff_from_bgr(name="Zeynep", crop_bgr=_make_person_crop((30, 180, 30), (20, 20, 20)))
        ok2, _, p2 = self.engine.enroll_staff_from_bgr(name="Zeynep", crop_bgr=_make_person_crop((20, 150, 50), (30, 30, 40)))
        self.assertTrue(ok1 and ok2)
        self.assertGreaterEqual(p2["poses_stored"], 2)
        self.assertIsNotNone(p2["photo_rel"])

        # 4) Top customers ranking
        bank = self.engine._customer_bank
        c1 = bank.identify_or_create(extract_person_embedding(_make_person_crop((200, 20, 20), (30, 30, 30))), timestamp="2026-12-19 10:00:00")
        c2 = bank.identify_or_create(extract_person_embedding(_make_person_crop((20, 20, 200), (200, 200, 20))), timestamp="2026-12-19 10:05:00")
        for _ in range(5):
            bank.increment_visit(c2["id"], timestamp="2026-12-19 11:00:00")
        top = self.engine.list_top_customers(limit=5)
        self.assertEqual(top[0]["id"], c2["id"])
        self.assertEqual(top[0]["rank"], 1)
        self.assertIn("Sadık", top[0]["loyalty_tier"])

        # 5) Environment cleanliness & clean reference
        ref_res = self.engine.capture_clean_reference()
        self.assertTrue(ref_res["ok"])
        self.assertGreaterEqual(ref_res["cleaning"]["environment_cleanliness_score"], 95.0)

    def test_v130_broom_detection_customer_portrait_and_instant_clip(self) -> None:
        import cv2
        # 1) Broom handle detection (diagonal stick extending to floor)
        frame = np.full((180, 320, 3), 50, dtype=np.uint8)
        cv2.line(frame, (125, 85), (168, 165), (240, 240, 240), 3)
        self.assertFalse(detect_broom_or_mop_near_person(frame, None, (95, 45, 50, 110)))
        cv2.line(frame, (150, 165), (184, 165), (240, 240, 240), 3)
        self.assertTrue(detect_broom_or_mop_near_person(frame, None, (95, 45, 50, 110)))
        blank = np.full((180, 320, 3), 50, dtype=np.uint8)
        self.assertFalse(detect_broom_or_mop_near_person(blank, None, (95, 45, 50, 110)))

        # 2) Customer portrait saved & present in top customers
        f_hd = np.full((360, 640, 3), 90, dtype=np.uint8)
        f_hd[60:260, 180:300] = (50, 140, 210)
        for i in range(4):
            self.engine.process_bgr_frame(f_hd, now_epoch=4000.0 + i * 0.25)
        prof = self.engine._customer_bank.identify_or_create(
            extract_person_embedding(_make_person_crop((100, 150, 200), (40, 40, 40))),
            timestamp="2026-12-19 14:15:00",
        )
        port = self.engine._save_person_portrait((90, 30, 60, 100), "customer_thumbs", f"cust_{prof['id']}")
        self.assertIsNotNone(port)
        self.engine._customer_bank.set_photo(prof["id"], port)
        top = self.engine.list_top_customers(limit=5)
        matched = [t for t in top if t["id"] == prof["id"]]
        self.assertEqual(matched[0]["photo_rel"], port)
        self.assertTrue((self.engine.storage_dir / port).is_file())

        # 3) Instant playable clip generated on theft alarm
        al = self.engine.trigger_product_stolen_alarm(reason="Klip testi", shelf_name="Ana Raf", now_epoch=4010.0)
        self.assertIsNotNone(al.get("clip_rel"))
        self.assertTrue((self.engine.storage_dir / al["clip_rel"]).is_file())
        self.engine.stop_continuous_alarm(resolved_by="Test")

    def test_v131_unpaid_alarm_pushes_prompt_and_live_staff_capture(self) -> None:
        # 1) Missing receipt (eksik fiş) MUST push a silent screen-only warning (NO continuous beep!)
        ev = self.engine.trigger_unpaid_exit_alarm(reason="Direkt fişsiz çıkış testi", now_epoch=5000.0)
        self.assertEqual(ev["beep_count"], 0)
        self.assertFalse(ev["continuous_alarm"])
        self.assertFalse(self.engine.get_status()["continuous_alarm_active"])
        prompts = self.engine.get_pos_prompts()
        self.assertGreaterEqual(len(prompts), 1)

        self.engine.stop_continuous_alarm(resolved_by="Kasiyer")
        self.assertFalse(self.engine.get_status()["continuous_alarm_active"])

        # 2) Live staff capture from camera frame
        f_live = np.full((360, 640, 3), 85, dtype=np.uint8)
        f_live[40:320, 200:420] = (40, 165, 95)
        self.engine.process_bgr_frame(f_live, now_epoch=5010.0)
        ok, msg, prof = self.engine.capture_staff_sample_from_live(name="Canan", role="personel")
        self.assertTrue(ok, msg)
        self.assertEqual(prof["name"], "Canan")
        self.assertIsNotNone(prof.get("photo_rel"))

    def test_v137_staff_id_grouping_and_face_vault_merge(self) -> None:
        # Grouping two Tapo samples under the same staff_id (e.g. Birdal)
        ok1, _, p1 = self.engine.enroll_staff_from_bgr(
            name="Birdal", crop_bgr=_make_person_crop((20, 150, 200), (30, 30, 30)), role="sahip", staff_id="staff_birdal"
        )
        ok2, _, p2 = self.engine.enroll_staff_from_bgr(
            name="Birdal", crop_bgr=_make_person_crop((40, 130, 180), (45, 45, 45)), role="sahip", staff_id="staff_birdal"
        )
        self.assertTrue(ok1 and ok2)
        self.assertEqual(p1["id"], p2["id"])
        self.assertEqual(p2["samples"], 2)

        # Verify guest profile stored in face vault surfaces in list_staff() and deletes cleanly
        vault = self.engine._get_face_vault()
        if vault is not None:
            vec = np.ones(128, dtype=np.float32) / np.sqrt(128.0)
            vault.enroll_embedding(customer_id="guest_omer", display_name="Misafir Can", embedding=vec, profile_type="guest", role="misafir")
            listed = self.engine.list_staff()
            guest_rows = [x for x in listed if x["id"] == "guest_omer"]
            self.assertEqual(len(guest_rows), 1)
            self.assertEqual(guest_rows[0]["profile_type"], "guest")
            self.assertTrue(guest_rows[0]["face_enrolled"])
            self.assertTrue(self.engine.delete_staff("guest_omer"))
            self.assertFalse(any(x["id"] == "guest_omer" for x in self.engine.list_staff()))


if __name__ == "__main__":
    unittest.main()


class DesktopMotionRecordingTests(unittest.TestCase):
    def test_requires_sustained_motion_detects_cleaning_and_stops_after_quiet(self):
        from app.services.tapo_camera_service import MotionRecordingPolicy

        policy = MotionRecordingPolicy()
        self.assertIsNone(policy.mode(1, motion=True, cleaning=False))
        self.assertIsNone(policy.mode(1.2, motion=False, cleaning=False))
        for frame in range(2):
            self.assertIsNone(policy.mode(2 + frame / 5, motion=True, cleaning=False))
        self.assertEqual(policy.mode(2.4, motion=True, cleaning=False), "motion")

        for frame in range(4):
            self.assertEqual(policy.mode(3 + frame / 5, motion=True, cleaning=True), "motion")
        self.assertEqual(policy.mode(3.8, motion=True, cleaning=True), "cleaning")
        self.assertEqual(policy.mode(6, motion=False, cleaning=True), "cleaning")
        self.assertIsNone(policy.mode(8, motion=False, cleaning=True))


    def test_recording_requires_independent_person_and_fresh_inside_track(self):
        from types import SimpleNamespace
        from app.services.tapo_camera_service import recording_person_tracks

        track = SimpleNamespace(last_side="inside", last_seen_epoch=10, first_seen_epoch=8,
                                box=(10, 10, 30, 80))
        self.assertEqual(recording_person_tracks([track], [], 10), [])
        self.assertEqual(recording_person_tracks([track], [(11, 12, 33, 80)], 10), [track])
        self.assertEqual(recording_person_tracks([track], [(11, 12, 33, 80)], 11), [])
        track.last_side = "outside"
        self.assertEqual(recording_person_tracks([track], [(11, 12, 33, 80)], 10), [])


    def test_v136_advanced_cleaning_tool_illumination_guard_and_tamper(self):
        import cv2
        # 1) Multi-cue broom / mop / sweeping / wiping detection
        frame = np.full((180, 320, 3), 50, dtype=np.uint8)
        cv2.line(frame, (125, 85), (168, 165), (240, 240, 240), 3)
        cv2.line(frame, (150, 165), (184, 165), (240, 240, 240), 3)
        res_broom = analyze_cleaning_tool_near_person(frame, None, (95, 45, 50, 110))
        self.assertTrue(res_broom["detected"])
        self.assertEqual(res_broom["tool_type"], "broom")
        self.assertGreaterEqual(res_broom["confidence"], 0.7)

        # Sweeping oscillation detection even when handle is angled toward camera
        blank = np.full((180, 320, 3), 50, dtype=np.uint8)
        res_sweep = analyze_cleaning_tool_near_person(
            blank, None, (95, 45, 50, 110),
            lower_motion_xs=[110.0, 132.0, 108.0, 136.0, 112.0],
        )
        self.assertTrue(res_sweep["detected"])
        self.assertEqual(res_sweep["tool_type"], "sweeping_motion")

        # Table wiping oscillation
        res_wipe = analyze_cleaning_tool_near_person(
            blank, None, (95, 45, 50, 110),
            mid_motion_xs=[100.0, 122.0, 102.0, 126.0, 104.0, 125.0],
        )
        self.assertTrue(res_wipe["detected"])
        self.assertEqual(res_wipe["tool_type"], "wiping")

        # 2) Illumination / flicker guard prevents sudden light switch from spawning fake customers
        with tempfile.TemporaryDirectory() as td:
            bank = StaffReIDBank(Path(td) / "staff_ill.json")
            tracker = PersonAndBagTracker(staff_bank=bank)
            dark = np.full((180, 320, 3), 35, dtype=np.uint8)
            bright = np.full((180, 320, 3), 185, dtype=np.uint8)
            tracker.update(dark, now_epoch=1.0)
            res_flash = tracker.update(bright, now_epoch=1.2)
            self.assertTrue(res_flash["illumination_shift"])
            self.assertEqual(len(res_flash["new_entries"]), 0)

        # 3) Frame quality & tamper detection
        covered = np.full((180, 320, 3), 12, dtype=np.uint8)
        q = assess_frame_quality(covered)
        self.assertTrue(q["tamper_suspected"])
        self.assertEqual(q["lighting_quality"], "Düşük Işık")

        # 4) Auto-scene cleaning verification via mark_tool_cleaning
        det = AutoSceneLayoutDetector()
        det.mark_tool_cleaning("floor", timestamp_str="2026-12-28 18:40:00", confidence=0.9)
        summary = det.get_cleaning_summary()
        self.assertTrue(summary["cleaning_verified"]["floor"])
        self.assertEqual(summary["last_cleaned_at"]["floor"], "2026-12-28 18:40:00")

    def test_v138_desktop_recording_process_frame_compatible_with_opencv5(self):
        """OpenCV 5.x removed cv2.HOGDescriptor; desktop_recording must never crash with AttributeError."""
        with tempfile.TemporaryDirectory() as td:
            eng = TapoGuardianEngine(storage_dir=Path(td), desktop_recording=False)
            eng.desktop_recording = True  # Test desktop_recording branch without requiring E: drive
            bg = np.full((360, 640, 3), 80, dtype=np.uint8)
            eng.process_bgr_frame(bg, now_epoch=100.0)
            fg = bg.copy()
            fg[90:300, 120:220] = (210, 140, 60)
            res = eng.process_bgr_frame(fg, now_epoch=101.0)
            self.assertIn("motion_for_recording", res)
            self.assertIn("cleaning_detected", res)
