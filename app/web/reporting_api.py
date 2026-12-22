from datetime import date, time, timedelta

from app.config import get_turkey_now

from flask import Blueprint, Response, jsonify, request

from app.services.finance_control_service import FinanceControlService
from app.services.report_export_service import build_a4_pdf_html, build_csv_bytes, build_xlsx_bytes


def create_reporting_blueprint(cloud_db, get_user_id, enforce_permission, forecast_service, ai_service):
    bp = Blueprint("reporting", __name__, url_prefix="/api/reporting")
    service = FinanceControlService(cloud_db)

    @bp.before_request
    def authorize():
        denied = enforce_permission("report:view", "REPORTING_CENTER_VIEW")
        if denied is not None:
            return denied
        if get_user_id() is None:
            return jsonify(ok=False, message="Oturum açmanız gerekiyor."), 401

    @bp.after_request
    def prevent_shared_cache(response):
        response.headers["Cache-Control"] = "private, no-store"
        return response

    def options():
        args = request.args
        start = date.fromisoformat(args["start"]).isoformat() if args.get("start") else None
        end = date.fromisoformat(args["end"]).isoformat() if args.get("end") else None
        if start and end and start > end:
            raise ValueError
        filters = {"include_cancelled": "1"}
        for key in ("staff", "product", "category", "customer", "payment_method", "tx_type",
                    "shift_part", "receipt_no", "channel", "note", "weekday"):
            if args.get(key):
                filters[key] = args[key][:160]
        for key in ("start_time", "end_time"):
            if args.get(key):
                filters[key] = time.fromisoformat(args[key]).isoformat()
        for key in ("min_amount", "max_amount"):
            if args.get(key):
                filters[key] = float(args[key])
        return dict(start=start, end=end, preset=args.get("preset", "today"), filters=filters)

    @bp.errorhandler(ValueError)
    def bad_value(_error):
        return jsonify(ok=False, message="Geçersiz rapor filtresi."), 400

    @bp.get("/daily-pc-archive")
    def daily_pc_archive():
        business_day = date.fromisoformat(request.args.get("date", ""))
        today = get_turkey_now().date()
        if business_day not in (today, today - timedelta(days=1)):
            return jsonify(ok=False, message="Otomatik arşiv yalnızca güncel iki günü kapsar."), 400
        day = business_day.isoformat()
        if cloud_db.firestore_db is not None:
            coverage = (cloud_db._hydrated_sales_since, cloud_db._hydrated_expenses_since,
                        cloud_db._hydrated_cash_movements_since)
            if not cloud_db._hydration_completed or any(not first or first > day for first in coverage):
                return jsonify(ok=False, message="Sunucuda günün verileri henüz hazır değil."), 503
        data = service.unified_ledger(
            get_user_id(), preset="custom", start=day, end=day, filters={"include_cancelled": "1"},
            export_all=True, hydrate=False,
        )
        return jsonify(**data, date=day, saved_at=get_turkey_now().isoformat())

    @bp.get("/<view>")
    def report(view):
        uid = get_user_id()
        opts = options()
        if view == "overview":
            hydrate_comparisons = request.headers.get("X-Platform") != "electron-desktop"
            return jsonify(service.overview(uid, **opts, hydrate_comparisons=hydrate_comparisons))
        views = {
            "charts": service.charts, "shifts": service.shift_archive,
            "cash": service.cash_ledger, "products": service.product_analysis, "eggs": service.egg_analysis,
            "staff": service.staff_performance,
        }
        if view in views:
            return jsonify(views[view](uid, **opts))
        if view == "ledger":
            return jsonify(service.unified_ledger(
                uid, **opts, page=int(request.args.get("page", 1)), page_size=int(request.args.get("page_size", 50)),
                sort=request.args.get("sort", "ts"), direction=request.args.get("direction", "desc"),
            ))
        if view == "compare":
            day = date.fromisoformat(request.args["date"]).isoformat()
            return jsonify(service.day_compare(uid, day, request.args.get("midday_id", type=int), filters=opts["filters"]))
        if view == "forecast":
            bundle = service.forecast_input(uid, **opts)
            return jsonify(forecast_service.generate_comprehensive_forecast(user_id=uid, reporting_bundle=bundle))
        return jsonify(ok=False, message="Rapor bulunamadı."), 404

    @bp.post("/advisor")
    def advisor():
        uid = get_user_id()
        opts = options()
        context = service.advisor_context(uid, **opts)
        metrics = context["metrics"]
        return jsonify(ai_service.analyze_sales_and_business({
            "total_revenue": metrics["revenue"],
            "total_transactions": metrics["tx_count"],
            "average_cart": metrics["avg_basket"],
            "top_products": context["top_profit_products"],
            "reporting_context": {
                "expected_cash": metrics["expected_cash"], "gross_profit": metrics["gross_profit"],
                "net_profit": metrics["net_profit"], "egg": metrics["egg"],
                "midday_vs_evening": context["midday_vs_evening"], "peak_hour": context["peak_hour"],
            },
        }, cloud_db.get_store_hours(user_id=uid)))

    @bp.get("/detail/<entity>/<int:entity_id>")
    def detail(entity, entity_id):
        data = service.ledger_detail(get_user_id(), entity, entity_id)
        return jsonify(data), 200 if data["ok"] else 404

    @bp.get("/export/<kind>/<fmt>")
    def export(kind, fmt):
        if fmt not in {"csv", "xlsx", "print"}:
            return jsonify(ok=False, message="Biçim bulunamadı."), 404
        uid = get_user_id()
        opts = options()
        report_data = service.export_payload(uid, kind, **opts)
        headers, rows = report_data["headers"], report_data["rows"]
        if fmt == "print":
            return Response(build_a4_pdf_html(
                report_title=report_data["title"], report_no="", period_label=report_data["period_label"],
                headers=headers, rows=rows, summary_cards=report_data["summary"], auto_print=False,
            ), mimetype="text/html")
        if fmt == "xlsx":
            data = build_xlsx_bytes("Rapor", headers, rows, report_title=report_data["title"],
                                    period_label=report_data["period_label"], summary_pairs=report_data["summary"])
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            data = build_csv_bytes(headers, rows)
            mime = "text/csv"
        return Response(data, mimetype=mime, headers={"Content-Disposition": f'attachment; filename="gallus-rapor.{fmt}"'})

    return bp
