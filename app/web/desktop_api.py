"""Gallus Mama Desktop & Gelişmiş Yönetici Paneli Flask API Blueprint'i.

Mevcut web_server.py uç noktalarını bozmadan şu modülleri ekler:
- Gelişmiş Veresiye Yönetici Paneli, Borç Düzeltme, Birleştirme, Arşivleme, Ekstre, CSV, WhatsApp
- Bireysel Personel Hesapları, Giriş/Çıkış Oturumları & Uzaktan Yönetici Onayları
- Kör Stok Sayımı & Kapalı Çuval -> Açık Mama (kg) Dönüşümü
- 18 Olaylı Bildirim Tercihleri & Benzersiz Event-UUID Push Dağıtımı
- Masaüstü Heartbeat & Bağlantı Durumu İzleme
- Gelecek Donanım & Yerel Yapay Zekâ Ürün Hareketi Olay Şeması
- Denetim Kaydı Filtreleme & CSV Dışa Aktarım
"""

from __future__ import annotations

from flask import Blueprint, Response, jsonify, request

from app.config import APP_VERSION, get_turkey_now_str
from app.services.operations_security_service import OperationsSecurityService
from app.services.security_service import (
    ROLE_CALISAN,
    get_audit_logs,
    log_unauthorized_attempt,
    validate_monetary_amount,
)
from app.services.veresiye_admin_service import VeresiyeAdminService


def create_desktop_blueprint(
    *,
    cloud_db,
    get_current_user_id,
    get_current_actor,
    enforce_permission,
    notify_data_change,
    get_client_ip,
) -> Blueprint:
    bp = Blueprint("gallus_desktop_api", __name__)
    veresiye_svc = VeresiyeAdminService(cloud_db)
    ops_svc = OperationsSecurityService(cloud_db)

    def _device_id() -> str | None:
        return (request.headers.get("X-Device-Id") or "").strip()[:80] or None

    def _deny_with_alert(permission: str, action_label: str):
        denied = enforce_permission(permission, action_label)
        if denied is not None:
            actor = get_current_actor()
            ops_svc.dispatch_event_notification(
                event_type="unauthorized_attempt",
                title="🚨 Yetkisiz İşlem Denemesi Engellendi",
                body=f"Kullanıcı: {actor.get('name')} ({actor.get('role')}) | Denenen: {action_label} ({request.method} {request.path})",
                url="/?open=audit",
                tag=f"unauth-{action_label.lower()}",
                coalesce_key=f"unauth:{actor.get('name')}:{action_label}",
                coalesce_window_sec=120,
                device_id=_device_id(),
                user_id=actor.get("user_id"),
                async_send=True,
            )
            return denied
        return None

    # ════════════════════════════════════════════════════════════════════
    # BÖLÜM 16 — MASAÜSTÜ HEARTBEAT & DURUM İZLEME
    # ════════════════════════════════════════════════════════════════════
    @bp.route("/api/desktop/heartbeat", methods=["POST"])
    def desktop_heartbeat():
        data = request.get_json(silent=True) or {}
        uid = get_current_user_id()
        rec = ops_svc.record_desktop_heartbeat(
            device_id=data.get("device_id") or _device_id() or "gm-desktop",
            hostname=data.get("hostname") or "",
            app_version=data.get("app_version") or APP_VERSION,
            last_sync_at=data.get("last_sync_at"),
            pending_queue_count=int(data.get("pending_queue_count") or 0),
            failed_queue_count=int(data.get("failed_queue_count") or 0),
            hardware_status=data.get("hardware_status") or {},
            ip_address=get_client_ip(),
            user_id=uid,
        )
        return jsonify({"ok": True, "heartbeat": rec, "server_time": get_turkey_now_str()})

    @bp.route("/api/desktop/status", methods=["GET"])
    def desktop_status():
        uid = get_current_user_id()
        status = ops_svc.get_desktop_status(user_id=uid)
        return jsonify({
            "ok": True,
            "app_version": APP_VERSION,
            "server_time": get_turkey_now_str(),
            **status,
        })

    # ════════════════════════════════════════════════════════════════════
    # BÖLÜM 8 — GELİŞMİŞ BİLDİRİM TERCİHLERİ & OLAY DAĞITIMI
    # ════════════════════════════════════════════════════════════════════
    @bp.route("/api/notifications/preferences", methods=["GET", "POST"])
    def notification_preferences_route():
        uid = get_current_user_id()
        if request.method == "POST":
            denied = _deny_with_alert("notifications:manage", "NOTIFICATION_PREFS_UPDATE")
            if denied:
                return denied
            data = request.get_json(silent=True) or {}
            prefs = ops_svc.save_notification_preferences(
                data.get("preferences") or data,
                user_id=uid,
                actor=get_current_actor(),
            )
            return jsonify({"ok": True, "message": "Bildirim tercihleri kaydedildi.", "preferences": prefs})

        return jsonify({"ok": True, "preferences": ops_svc.get_notification_preferences(user_id=uid)})

    @bp.route("/api/notifications/history", methods=["GET"])
    def notification_history_route():
        denied = _deny_with_alert("report:view", "NOTIFICATION_HISTORY_VIEW")
        if denied:
            return denied
        uid = get_current_user_id()
        limit = request.args.get("limit", default=50, type=int)
        return jsonify({"ok": True, "events": ops_svc.list_notification_history(user_id=uid, limit=limit)})

    @bp.route("/api/notifications/dispatch", methods=["POST"])
    def notification_dispatch_route():
        data = request.get_json(silent=True) or {}
        uid = get_current_user_id()
        title = str(data.get("title") or "").strip()
        body = str(data.get("body") or "").strip()
        if not title:
            return jsonify({"ok": False, "message": "Bildirim başlığı zorunludur!"}), 400
        res = ops_svc.dispatch_event_notification(
            event_type=data.get("event_type") or "desktop_event",
            title=title,
            body=body,
            url=data.get("url") or "/",
            tag=data.get("tag"),
            event_uuid=data.get("event_uuid"),
            metadata=data.get("metadata") or {},
            device_id=data.get("device_id") or _device_id(),
            device_timestamp=data.get("device_timestamp"),
            coalesce_key=data.get("coalesce_key"),
            coalesce_window_sec=data.get("coalesce_window_sec"),
            is_test_event=bool(data.get("is_test")),
            user_id=uid,
            async_send=False,
        )
        return jsonify(res)

    # ════════════════════════════════════════════════════════════════════
    # BÖLÜM 9 — GELİŞMİŞ VERESİYE YÖNETİMİ & FİNANSAL KAYIT GÜVENLİĞİ
    # ════════════════════════════════════════════════════════════════════
    @bp.route("/api/credit/reports/summary", methods=["GET"])
    def credit_admin_dashboard_route():
        denied = _deny_with_alert("credit:view", "CREDIT_ADMIN_SUMMARY")
        if denied:
            return denied
        uid = get_current_user_id()
        dash = veresiye_svc.get_admin_dashboard(
            user_id=uid,
            search=request.args.get("search", ""),
            filter_mode=request.args.get("filter", "all"),
            sort_by=request.args.get("sort", "balance_desc"),
        )
        return jsonify({"ok": True, **dash})

    @bp.route("/api/credit/customers/<int:customer_id>", methods=["PUT", "PATCH"])
    def update_credit_customer_route(customer_id: int):
        denied = _deny_with_alert("credit:manage", "CREDIT_CUSTOMER_UPDATE")
        if denied:
            return denied
        data = request.get_json(silent=True) or {}
        uid = get_current_user_id()
        ok, msg, rec = veresiye_svc.update_customer_profile(
            customer_id=customer_id,
            name=data.get("name"),
            phone=data.get("phone"),
            note=data.get("note"),
            due_date=data.get("due_date"),
            loyalty_opt_in=data.get("loyalty_opt_in"),
            communication_consent=data.get("communication_consent"),
            user_id=uid,
            actor=get_current_actor(),
            device_id=_device_id(),
        )
        if ok:
            notify_data_change(uid)
        return jsonify({"ok": ok, "message": msg, "customer": rec}), (200 if ok else 400)

    @bp.route("/api/credit/customers/<int:customer_id>/archive", methods=["POST"])
    def archive_credit_customer_route(customer_id: int):
        denied = _deny_with_alert("credit:archive", "CREDIT_CUSTOMER_ARCHIVE")
        if denied:
            return denied
        data = request.get_json(silent=True) or {}
        uid = get_current_user_id()
        ok, msg, rec = veresiye_svc.archive_customer(
            customer_id=customer_id,
            archive=bool(data.get("archive", True)),
            reason=str(data.get("reason") or "").strip(),
            user_id=uid,
            actor=get_current_actor(),
            device_id=_device_id(),
        )
        if ok:
            notify_data_change(uid)
        return jsonify({"ok": ok, "message": msg, "customer": rec}), (200 if ok else 400)

    @bp.route("/api/credit/customers/merge", methods=["POST"])
    def merge_credit_customers_route():
        denied = _deny_with_alert("credit:merge", "CREDIT_CUSTOMERS_MERGE")
        if denied:
            return denied
        data = request.get_json(silent=True) or {}
        src_id = data.get("source_customer_id")
        dst_id = data.get("target_customer_id")
        if not src_id or not dst_id:
            return jsonify({"ok": False, "message": "Kaynak ve hedef müşteri seçimi zorunludur!"}), 400
        uid = get_current_user_id()
        ok, msg, info = veresiye_svc.merge_customers(
            source_customer_id=int(src_id),
            target_customer_id=int(dst_id),
            reason=str(data.get("reason") or "").strip(),
            user_id=uid,
            actor=get_current_actor(),
            device_id=_device_id(),
        )
        if ok:
            notify_data_change(uid)
        return jsonify({"ok": ok, "message": msg, "merge": info}), (200 if ok else 400)

    @bp.route("/api/credit/customers/<int:customer_id>/adjust", methods=["POST"])
    def adjust_credit_debt_route(customer_id: int):
        denied = _deny_with_alert("credit:adjust", "CREDIT_DEBT_ADJUSTMENT")
        if denied:
            return denied
        data = request.get_json(silent=True) or {}
        adj_type = str(data.get("adjustment_type") or "").strip().lower()
        chk = validate_monetary_amount(
            data.get("amount"),
            field_label="Borç düzenleme tutarı",
            allow_zero=(adj_type == "set_balance"),
            confirm_high_amount=bool(data.get("confirm_high_amount", False)),
        )
        if not chk["ok"]:
            return jsonify({"ok": False, "message": chk["message"], "requires_confirmation": chk["requires_confirmation"]}), (409 if chk["requires_confirmation"] else 400)

        uid = get_current_user_id()
        actor = get_current_actor()
        ok, msg, rec = veresiye_svc.add_debt_adjustment(
            customer_id=customer_id,
            adjustment_type=data.get("adjustment_type") or "",
            amount=chk["value"],
            reason=str(data.get("reason") or "").strip(),
            tx_date=data.get("tx_date"),
            due_date=data.get("due_date"),
            idempotency_key=data.get("idempotency_key") or request.headers.get("X-Idempotency-Key"),
            user_id=uid,
            actor=actor,
            device_id=_device_id(),
        )
        if ok:
            notify_data_change(uid)
            ops_svc.dispatch_event_notification(
                event_type="credit_debt_edited",
                title=f"📒 Veresiye Borcu Düzenlendi: {rec.get('customer_name')}",
                body=f"{actor.get('name')} | İşlem: {rec.get('adjustment_type')} ({rec.get('amount', 0):.2f} ₺) | Yeni bakiye: {rec.get('new_balance', 0):.2f} ₺",
                url=f"/?open=credit&customer_id={customer_id}",
                tag=f"credit-adj-{customer_id}",
                event_uuid=f"credit-adj:{uid}:{rec.get('tx_uuid') or rec.get('id')}",
                device_id=_device_id(),
                user_id=uid,
                async_send=True,
            )
        return jsonify({"ok": ok, "message": msg, "adjustment": rec}), (200 if ok else 400)

    @bp.route("/api/credit/transactions/<int:tx_id>", methods=["PUT", "PATCH"])
    def edit_credit_tx_route(tx_id: int):
        denied = _deny_with_alert("credit:adjust", "CREDIT_TX_EDIT")
        if denied:
            return denied
        data = request.get_json(silent=True) or {}
        uid = get_current_user_id()
        ok, msg, rec = veresiye_svc.edit_transaction(
            tx_id=tx_id,
            new_tx_date=data.get("tx_date"),
            new_amount=data.get("amount"),
            new_payment_method=data.get("payment_method"),
            reason=str(data.get("reason") or "").strip(),
            user_id=uid,
            actor=get_current_actor(),
            device_id=_device_id(),
        )
        if ok:
            notify_data_change(uid)
        return jsonify({"ok": ok, "message": msg, "transaction": rec}), (200 if ok else 400)

    @bp.route("/api/credit/customers/<int:customer_id>/statement", methods=["GET"])
    def credit_statement_route(customer_id: int):
        denied = _deny_with_alert("credit:view", "CREDIT_STATEMENT_VIEW")
        if denied:
            return denied
        uid = get_current_user_id()
        fmt = str(request.args.get("format") or "json").lower()
        if fmt == "csv":
            csv_data = veresiye_svc.export_credit_csv(user_id=uid, customer_id=customer_id)
            return Response(
                "\ufeff" + csv_data,
                mimetype="text/csv; charset=utf-8",
                headers={"Content-Disposition": f"attachment; filename=veresiye_ekstre_{customer_id}.csv"},
            )
        detail = cloud_db.get_credit_customer_detail(customer_id=customer_id, user_id=uid)
        if not detail:
            return jsonify({"ok": False, "message": "Müşteri bulunamadı!"}), 404
        return jsonify({"ok": True, "business_name": "Gallus Mama", "generated_at": get_turkey_now_str(), **detail})

    @bp.route("/api/credit/reports/export", methods=["GET"])
    def credit_export_csv_route():
        denied = _deny_with_alert("credit:manage", "CREDIT_REPORT_EXPORT")
        if denied:
            return denied
        uid = get_current_user_id()
        csv_data = veresiye_svc.export_credit_csv(user_id=uid)
        return Response(
            "\ufeff" + csv_data,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=gallus_veresiye_raporu.csv"},
        )

    @bp.route("/api/credit/customers/<int:customer_id>/whatsapp-message", methods=["GET", "POST"])
    def credit_whatsapp_route(customer_id: int):
        denied = _deny_with_alert("credit:view", "CREDIT_WHATSAPP_REMINDER")
        if denied:
            return denied
        uid = get_current_user_id()
        data = request.get_json(silent=True) or {}
        ok, msg, res = veresiye_svc.build_whatsapp_reminder(
            customer_id=customer_id,
            custom_message=data.get("message") or request.args.get("message"),
            user_id=uid,
        )
        return jsonify({"ok": ok, "message": msg, "whatsapp": res}), (200 if ok else 404)

    # ════════════════════════════════════════════════════════════════════
    # BÖLÜM 10 — PERSONEL HESAPLARI, ÇIKIŞ & YÖNETİCİ ONAY MEKANİZMASI
    # ════════════════════════════════════════════════════════════════════
    @bp.route("/api/staff/accounts", methods=["GET", "POST"])
    def staff_accounts_route():
        denied = _deny_with_alert("users:manage", "STAFF_ACCOUNTS_MANAGE")
        if denied:
            return denied
        uid = get_current_user_id()
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            if "disallow_shared_staff_login" in data and not data.get("username"):
                ops_svc.set_security_policy(
                    "disallow_shared_staff_login",
                    "true" if data.get("disallow_shared_staff_login") else "false",
                    user_id=uid,
                    actor=get_current_actor(),
                )
                return jsonify({"ok": True, "message": "Ortak hesap güvenlik politikası güncellendi.", **ops_svc.list_staff_accounts(user_id=uid)})
            ok, msg, rec = ops_svc.create_staff_account(
                full_name=data.get("full_name") or "",
                username=data.get("username") or "",
                pin=data.get("pin") or "",
                role=data.get("role") or ROLE_CALISAN,
                can_create_credit_customer=bool(data.get("can_create_credit_customer", True)),
                user_id=uid,
                actor=get_current_actor(),
            )
            return jsonify({"ok": ok, "message": msg, "account": rec}), (200 if ok else 400)

        return jsonify({"ok": True, **ops_svc.list_staff_accounts(user_id=uid)})

    @bp.route("/api/auth/logout", methods=["POST"])
    def auth_logout_route():
        actor = get_current_actor()
        uid = get_current_user_id()
        ops_svc.record_staff_logout(
            staff_name=actor.get("name") or "Kullanıcı",
            role=actor.get("role") or ROLE_CALISAN,
            device_id=_device_id(),
            ip_address=get_client_ip(),
            user_id=uid,
            actor=actor,
        )
        ops_svc.dispatch_event_notification(
            event_type="staff_logout",
            title=f"🚪 Personel Çıkış Yaptı: {actor.get('name')}",
            body=f"Rol: {actor.get('role')} | Saat: {get_turkey_now_str('%H:%M')}",
            url="/?open=audit",
            tag="staff-logout",
            device_id=_device_id(),
            user_id=uid,
            async_send=True,
        )
        resp = jsonify({"ok": True, "message": "Oturum güvenli şekilde kapatıldı."})
        resp.delete_cookie("stok_gate_token")
        return resp

    @bp.route("/api/approvals", methods=["GET", "POST"])
    def approvals_route():
        uid = get_current_user_id()
        if request.method == "POST":
            denied = _deny_with_alert("approvals:request", "APPROVAL_REQUEST_CREATE")
            if denied:
                return denied
            data = request.get_json(silent=True) or {}
            ok, msg, rec = ops_svc.create_approval_request(
                action_type=data.get("action_type") or "critical_action",
                entity_type=data.get("entity_type") or "sale",
                entity_id=data.get("entity_id"),
                title=data.get("title") or "Yönetici Onay Talebi",
                reason=data.get("reason") or "",
                payload=data.get("payload") or {},
                actor=get_current_actor(),
                device_id=_device_id(),
                user_id=uid,
            )
            return jsonify({"ok": ok, "message": msg, "approval": rec}), (200 if ok else 400)

        denied = _deny_with_alert("approvals:request", "APPROVAL_LIST_VIEW")
        if denied:
            return denied
        status_filter = request.args.get("status", "all")
        items = ops_svc.list_approvals(status=status_filter, user_id=uid)
        pending_count = sum(1 for x in items if x.get("status") == "pending")
        return jsonify({"ok": True, "approvals": items, "pending_count": pending_count})

    @bp.route("/api/approvals/<int:approval_id>/decide", methods=["POST"])
    def decide_approval_route(approval_id: int):
        denied = _deny_with_alert("approvals:decide", "APPROVAL_DECIDE")
        if denied:
            return denied
        data = request.get_json(silent=True) or {}
        uid = get_current_user_id()
        ok, msg, rec = ops_svc.decide_approval(
            approval_id=approval_id,
            decision=data.get("decision") or "",
            note=str(data.get("note") or "").strip(),
            actor=get_current_actor(),
            device_id=_device_id(),
            user_id=uid,
        )
        if ok:
            notify_data_change(uid)
        return jsonify({"ok": ok, "message": msg, "approval": rec}), (200 if ok else 400)

    # ════════════════════════════════════════════════════════════════════
    # BÖLÜM 11 — KÖR STOK SAYIMI & KAPALI ÇUVAL -> AÇIK MAMA (KG)
    # ════════════════════════════════════════════════════════════════════
    @bp.route("/api/stock-counts/products", methods=["GET"])
    def blind_stock_count_products_route():
        denied = _deny_with_alert("stock:count_blind", "BLIND_STOCK_COUNT_LOAD")
        if denied:
            return denied
        uid = get_current_user_id()
        actor = get_current_actor()
        products = ops_svc.get_blind_count_products(
            mode=request.args.get("mode", "full"),
            category_id=request.args.get("category_id", type=int),
            sample_size=request.args.get("sample_size", default=15, type=int),
            actor_role=actor.get("role", ROLE_CALISAN),
            user_id=uid,
        )
        return jsonify({"ok": True, "blind_mode": actor.get("role") == ROLE_CALISAN, "products": products})

    @bp.route("/api/stock-counts/submit", methods=["POST"])
    def submit_blind_stock_count_route():
        denied = _deny_with_alert("stock:count_blind", "BLIND_STOCK_COUNT_SUBMIT")
        if denied:
            return denied
        data = request.get_json(silent=True) or {}
        uid = get_current_user_id()
        ok, msg, res = ops_svc.submit_blind_stock_count(
            items=data.get("items") or [],
            mode=data.get("mode") or "full",
            category_id=data.get("category_id"),
            notes=data.get("notes") or "",
            idempotency_key=data.get("idempotency_key") or request.headers.get("X-Idempotency-Key"),
            actor=get_current_actor(),
            device_id=_device_id(),
            user_id=uid,
        )
        if ok:
            notify_data_change(uid)
        return jsonify({"ok": ok, "message": msg, "result": res}), (200 if ok else 400)

    @bp.route("/api/stock-counts", methods=["GET"])
    def list_blind_stock_counts_route():
        denied = _deny_with_alert("stock:count_review", "BLIND_STOCK_COUNT_LIST")
        if denied:
            return denied
        uid = get_current_user_id()
        return jsonify({"ok": True, "counts": ops_svc.list_blind_stock_counts(user_id=uid)})

    @bp.route("/api/stock-counts/<int:count_id>", methods=["GET"])
    def detail_blind_stock_count_route(count_id: int):
        denied = _deny_with_alert("stock:count_review", "BLIND_STOCK_COUNT_DETAIL")
        if denied:
            return denied
        uid = get_current_user_id()
        detail = ops_svc.get_blind_stock_count_detail(count_id=count_id, user_id=uid)
        if not detail:
            return jsonify({"ok": False, "message": "Stok sayım kaydı bulunamadı!"}), 404
        return jsonify({"ok": True, **detail})

    @bp.route("/api/stock-counts/<int:count_id>/resolve", methods=["POST"])
    def resolve_blind_stock_count_route(count_id: int):
        denied = _deny_with_alert("stock:count_review", "BLIND_STOCK_COUNT_RESOLVE")
        if denied:
            return denied
        data = request.get_json(silent=True) or {}
        item_id = data.get("item_id")
        if not item_id:
            return jsonify({"ok": False, "message": "item_id zorunludur!"}), 400
        uid = get_current_user_id()
        ok, msg = ops_svc.resolve_blind_stock_count_item(
            count_id=count_id,
            item_id=int(item_id),
            action=data.get("action") or "",
            note=data.get("note") or "",
            actor=get_current_actor(),
            device_id=_device_id(),
            user_id=uid,
        )
        if ok:
            notify_data_change(uid)
        return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

    @bp.route("/api/products/bag-conversion", methods=["POST"])
    def bag_conversion_route():
        denied = _deny_with_alert("stock:bag_convert", "BAG_TO_OPEN_KG_CONVERSION")
        if denied:
            return denied
        data = request.get_json(silent=True) or {}
        uid = get_current_user_id()
        ok, msg, rec = ops_svc.convert_closed_bag_to_open_kg(
            closed_product_id=int(data.get("closed_product_id") or 0),
            open_product_id=int(data.get("open_product_id") or 0),
            bags_opened=float(data.get("bags_opened") or 0),
            kg_per_bag=float(data.get("kg_per_bag") or 0),
            note=data.get("note") or "",
            actor=get_current_actor(),
            device_id=_device_id(),
            user_id=uid,
        )
        if ok:
            notify_data_change(uid)
        return jsonify({"ok": ok, "message": msg, "conversion": rec}), (200 if ok else 400)

    # ════════════════════════════════════════════════════════════════════
    # BÖLÜM 12, 13 & 18 — DONANIM/AI OLAY ŞEMASI VE DENETİM CSV
    # ════════════════════════════════════════════════════════════════════
    @bp.route("/api/hardware/events", methods=["GET", "POST"])
    def hardware_events_route():
        uid = get_current_user_id()
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            ok, msg, rec = ops_svc.record_hardware_event(data, user_id=uid)
            return jsonify({"ok": ok, "message": msg, "event": rec}), (200 if ok else 400)
        denied = _deny_with_alert("report:view", "HARDWARE_EVENTS_VIEW")
        if denied:
            return denied
        return jsonify({"ok": True, **ops_svc.list_hardware_and_ai_events(user_id=uid)})

    @bp.route("/api/ai/product-movements", methods=["GET", "POST"])
    def ai_product_movements_route():
        uid = get_current_user_id()
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            ok, msg, rec = ops_svc.record_ai_product_movement(data, user_id=uid)
            return jsonify({"ok": ok, "message": msg, "event": rec}), (200 if ok else 400)
        denied = _deny_with_alert("report:view", "AI_MOVEMENTS_VIEW")
        if denied:
            return denied
        return jsonify({"ok": True, **ops_svc.list_hardware_and_ai_events(user_id=uid)})

    @bp.route("/api/audit-logs/export", methods=["GET"])
    def audit_logs_export_csv_route():
        denied = _deny_with_alert("audit:view", "AUDIT_LOGS_EXPORT")
        if denied:
            return denied
        uid = get_current_user_id()
        csv_data = ops_svc.export_audit_logs_csv(
            user_id=uid,
            entity_type=request.args.get("entity_type"),
            action=request.args.get("action"),
            start_date=request.args.get("start_date"),
            end_date=request.args.get("end_date"),
            limit=request.args.get("limit", default=500, type=int),
        )
        return Response(
            "\ufeff" + csv_data,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=gallus_denetim_kayitlari.csv"},
        )

    # Attach helper service on blueprint for gate_verify reuse
    bp.ops_service = ops_svc
    bp.veresiye_service = veresiye_svc
    return bp
