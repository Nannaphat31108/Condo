"""โปรแกรมบริหารนิติบุคคลอาคารชุด / หมู่บ้าน"""
import os
import secrets
import time

# เวลาไทย: เซิร์ฟเวอร์ (เช่น Render) ใช้เวลา UTC ซึ่งช้ากว่าไทย 7 ชั่วโมง ทำให้ "วันนี้" ผิดวัน
# (ใบเสร็จช่วงเช้าก่อน 7 โมงไปลงวันก่อนหน้า และไม่ขึ้นในรายงานรายวัน) ตั้ง CONDO_TZ เพื่อเปลี่ยนได้
os.environ["TZ"] = os.environ.get("CONDO_TZ", "ICT-7")  # UTC+7 ไม่ต้องพึ่งไฟล์ tzdata
if hasattr(time, "tzset"):
    time.tzset()

from flask import Flask, abort, request, session

from . import auth, billing, db


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("CONDO_SECRET_KEY"),
        DATABASE=os.environ.get("CONDO_DATABASE", os.path.join(app.instance_path, "condo.sqlite3")),
        # บนเซิร์ฟเวอร์ที่ใช้ HTTPS (เช่น Render) ให้ส่ง cookie ผ่าน HTTPS เท่านั้น
        SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER") or os.environ.get("CONDO_HTTPS")),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # หน้ากรอกรวมมีช่องกรอกหลายพันช่อง (ประมาณ 200 ห้อง x หลายรายการ)
        MAX_FORM_PARTS=50_000,
    )
    if test_config:
        app.config.update(test_config)
    if os.environ.get("RENDER"):
        # อยู่หลัง proxy ของ Render: ให้รู้ว่าเว็บเปิดผ่าน https และชื่อโดเมนจริง
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
    os.makedirs(app.instance_path, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(app.config["DATABASE"])), exist_ok=True)

    if not app.config["SECRET_KEY"]:
        # เก็บ secret key ไว้ในโฟลเดอร์ instance เพื่อให้ session ไม่หลุดเมื่อรีสตาร์ท
        key_file = os.path.join(app.instance_path, "secret_key")
        if not os.path.exists(key_file):
            with open(key_file, "w") as f:
                f.write(secrets.token_hex(32))
        with open(key_file) as f:
            app.config["SECRET_KEY"] = f.read().strip()

    app.teardown_appcontext(db.close_db)
    with app.app_context():
        db.init_db(db.get_db())

    @app.before_request
    def csrf_protect():
        if request.method == "POST":
            token = session.get("_csrf")
            if not token or request.form.get("_csrf") != token:
                abort(400, "CSRF token ไม่ถูกต้อง กรุณาโหลดหน้าใหม่แล้วลองอีกครั้ง")

    def csrf_token():
        if "_csrf" not in session:
            session["_csrf"] = secrets.token_hex(16)
        return session["_csrf"]

    # globals ใช้ได้ทั้งในเทมเพลตและ macro ที่ import เข้ามา
    app.jinja_env.globals.update(
        csrf_token=csrf_token,
        METHOD_LABELS=billing.METHOD_LABELS,
        FREQUENCY_LABELS=billing.FREQUENCY_LABELS,
        STATUS_LABELS=billing.STATUS_LABELS,
        THAI_MONTHS=billing.THAI_MONTHS,
        UNIT_TYPE_LABELS=billing.UNIT_TYPE_LABELS,
        CHARGE_UNIT_TYPE_LABELS=billing.CHARGE_UNIT_TYPE_LABELS,
        is_owner=auth.is_owner,
    )

    @app.context_processor
    def inject_settings():
        return {"settings": db.get_settings()}

    @app.template_filter("baht")
    def baht(value):
        return f"{float(value or 0):,.2f}"

    @app.template_filter("num")
    def num(value):
        return billing.fmt_num(value or 0)

    app.add_template_filter(billing.period_label, "period")
    app.add_template_filter(billing.bahttext, "bahttext")
    app.add_template_filter(billing.thai_date, "thaidate")
    app.add_template_filter(billing.thai_date_short, "thaidate_short")
    app.add_template_filter(billing.invoice_period_label, "invperiod")

    from . import views_admin, views_debts, views_expenses, views_resident  # noqa: F401 (เพิ่ม route ใน admin)
    app.register_blueprint(auth.bp)
    app.register_blueprint(views_admin.bp)
    app.register_blueprint(views_resident.bp)
    app.add_url_rule("/", endpoint="index", view_func=auth.index)
    return app
