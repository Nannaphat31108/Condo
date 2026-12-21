import re

import pytest

from condo import billing, create_app
from condo.db import get_db


# ---------------------------------------------------------------- unit tests: calculation
def ct(**kw):
    base = dict(id=1, name="x", method="fixed", rate=0, tiers="[]", fixed_fee=0, min_charge=0,
                unit_label="หน่วย", vat_percent=0, sort_order=0)
    base.update(kw)
    return base


def reading(prev, curr):
    return {"prev_reading": prev, "curr_reading": curr}


def test_water_flat_rate_then_per_unit():
    water = ct(method="meter_rate", rate=16, min_charge=65)
    amounts = {u: billing.compute_item(water, {}, reading(100, 100 + u))["amount"] for u in (0, 1, 4, 5, 10)}
    assert amounts == {0: 0, 1: 65, 4: 65, 5: 80, 10: 160}  # ไม่มีการใช้เลย ไม่เรียกเก็บ
    assert "เหมาจ่าย" in billing.compute_item(water, {}, reading(0, 3))["detail"]


def test_meter_rate_with_min_charge():
    water = ct(method="meter_rate", rate=18, min_charge=100)
    assert billing.compute_item(water, {}, reading(100, 110))["amount"] == 180
    assert billing.compute_item(water, {}, reading(100, 102))["amount"] == 100
    assert billing.compute_item(water, {}, None) is None


def test_meter_tiered_progressive():
    tiers = [{"upto": 10, "rate": 10}, {"upto": 30, "rate": 15}, {"upto": None, "rate": 20}]
    elec = ct(method="meter_tiered", tiers=tiers, fixed_fee=20)
    assert billing.compute_item(elec, {}, reading(0, 35))["amount"] == 10 * 10 + 20 * 15 + 5 * 20 + 20
    assert billing.compute_item(elec, {}, reading(0, 5))["amount"] == 50 + 20
    # ขั้นสุดท้ายมีเพดาน: หน่วยที่เกินคิดด้วยอัตราขั้นสุดท้าย
    capped = ct(method="meter_tiered", tiers=[{"upto": 10, "rate": 1}, {"upto": 20, "rate": 2}])
    assert billing.compute_item(capped, {}, reading(0, 25))["amount"] == 10 + 15 * 2


def test_fixed_per_area_vat_and_override():
    assert billing.compute_item(ct(rate=30), {})["amount"] == 30
    area = billing.compute_item(ct(method="per_area", rate=35, vat_percent=7), {"area_sqm": 30})
    assert area["amount"] == 1050 and area["vat_amount"] == 73.5
    assert billing.compute_item(ct(rate=30), {}, override=99)["amount"] == 99


def test_charge_applies_frequency_and_window():
    row = dict(active=1, start_period=None, end_period=None, frequency="monthly", bill_month=None, apply_to="all",
               unit_type="all", manual_amount=0)
    room, shop = {"id": 1, "unit_type": "room"}, {"id": 2, "unit_type": "shop"}
    assert billing.charge_applies(row, "2026-05", room, {})
    assert not billing.charge_applies({**row, "frequency": "yearly", "bill_month": 1}, "2026-05", room, {})
    assert billing.charge_applies({**row, "frequency": "yearly", "bill_month": 5}, "2026-05", room, {})
    assert billing.charge_applies({**row, "frequency": "once", "start_period": "2026-05"}, "2026-05", room, {})
    assert not billing.charge_applies({**row, "frequency": "once", "start_period": "2026-05"}, "2026-06", room, {})
    assert not billing.charge_applies({**row, "end_period": "2026-04"}, "2026-05", room, {})
    assert not billing.charge_applies({**row, "apply_to": "selected"}, "2026-05", room, {2: None})
    assert billing.charge_applies({**row, "apply_to": "selected"}, "2026-05", shop, {2: None})
    # แยกห้องชุด / ร้านค้า
    assert not billing.charge_applies({**row, "unit_type": "shop"}, "2026-05", room, {})
    assert billing.charge_applies({**row, "unit_type": "shop"}, "2026-05", shop, {})
    # กรอกยอดเองรายห้อง: เก็บเฉพาะห้องที่กรอกยอด
    rent = {**row, "unit_type": "shop", "manual_amount": 1}
    assert not billing.charge_applies(rent, "2026-05", shop, {})
    assert billing.charge_applies(rent, "2026-05", shop, {2: 3500})


def test_bahttext_and_numbering_helpers():
    assert billing.bahttext(1510) == "หนึ่งพันห้าร้อยสิบบาทถ้วน"
    assert billing.bahttext(21.25) == "ยี่สิบเอ็ดบาทยี่สิบห้าสตางค์"
    assert billing.bahttext(101) == "หนึ่งร้อยเอ็ดบาทถ้วน"
    assert billing.bahttext(1) == "หนึ่งบาทถ้วน"
    assert billing.bahttext(11_000_000) == "สิบเอ็ดล้านบาทถ้วน"
    assert billing.bahttext(0.5) == "ห้าสิบสตางค์"
    assert billing.thai_date("2026-10-09") == "9 ตุลาคม 2569"


def test_period_helpers():
    assert billing.period_label("2026-10") == "ตุลาคม 2569"
    assert billing.prev_period("2026-01") == "2025-12"


# ---------------------------------------------------------------- integration tests
@pytest.fixture
def app(tmp_path):
    return create_app({"TESTING": True, "DATABASE": str(tmp_path / "t.sqlite3"), "SECRET_KEY": "test"})


@pytest.fixture
def client(app):
    return app.test_client()


class _FormParser(__import__("html.parser").parser.HTMLParser):
    """เก็บค่าฟอร์มแบบที่เบราว์เซอร์ส่ง (ช่องกรอก, hidden, checkbox ที่ติ๊ก)"""
    def __init__(self, form_id):
        super().__init__()
        self.form_id, self.inside, self.data = form_id, False, {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.inside = a.get("id") == self.form_id
        elif tag == "input" and self.inside and a.get("name"):
            kind = a.get("type", "text")
            if kind == "checkbox":
                if "checked" in a:
                    self.data[a["name"]] = a.get("value", "on")
            elif kind not in ("submit", "button"):
                self.data[a["name"]] = a.get("value") or ""

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False


def sheet_form(client, url):
    parser = _FormParser("sheet-form")
    parser.feed(client.get(url).get_data(as_text=True))
    return parser.data


class Session:
    def __init__(self, client):
        self.c = client

    def token(self):
        html = self.c.get("/login").get_data(as_text=True)
        found = re.search(r'name="_csrf" value="([^"]+)"', html)
        if found:
            return found.group(1)
        with self.c.session_transaction() as s:
            return s["_csrf"]

    def post(self, url, data=None, **kw):
        data = dict(data or {})
        data["_csrf"] = self.token()
        return self.c.post(url, data=data, **kw)

    def login(self, username, password):
        return self.post("/login", {"username": username, "password": password})


def test_login_required_and_csrf(client):
    assert client.get("/admin/").status_code == 302
    assert client.post("/login", data={"username": "admin", "password": "admin123"}).status_code == 400
    s = Session(client)
    assert s.login("admin", "wrong").status_code == 200
    assert s.login("admin", "admin123").headers["Location"] == "/"
    assert client.get("/admin/").status_code == 200


def test_full_billing_flow(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/import", {"csv_text": "101,A,1,30,สมชาย,081\n102,A,1,40,สมหญิง,082\n"})
    with app.app_context():
        db = get_db()
        # ค่าเริ่มต้น: ห้องชุดไม่มีค่าไฟ (จ่ายการไฟฟ้าเอง)
        assert not db.execute("SELECT 1 FROM charge_types WHERE active=1 AND unit_type='room'"
                              " AND name LIKE 'ค่าไฟ%'").fetchone()
    # ทดสอบค่ามิเตอร์ตัวที่สอง: เพิ่มค่าไฟห้องชุดเอง
    s.post("/admin/charges/new", {"name": "ค่าไฟฟ้า", "method": "meter_rate", "rate": "8", "frequency": "monthly",
                                  "apply_to": "all", "unit_type": "room", "active": "1", "sort_order": "20",
                                  "unit_label": "kWh"})
    with app.app_context():
        db = get_db()
        units = {r["unit_no"]: r["id"] for r in db.execute("SELECT * FROM units")}
        cts = {r["name"]: r["id"] for r in db.execute("SELECT * FROM charge_types WHERE active=1 OR unit_type='shop'")}
    assert set(units) == {"101", "102"}

    # เพิ่มค่าบริการใหม่เฉพาะห้อง 102: ค่าที่จอดรถ 500
    s.post("/admin/charges/new", {"name": "ค่าที่จอดรถ", "method": "fixed", "rate": "500", "frequency": "monthly",
                                  "apply_to": "selected", f"unit_{units['102']}": "1", "active": "1",
                                  "sort_order": "60", "unit_label": "คัน"})
    # จดมิเตอร์ น้ำ + ไฟ (ห้อง 102 ยังไม่จดไฟ)
    s.post("/admin/meters", {"period": "2026-09", "charge_type_id": cts["ค่าน้ำประปา"],
                             f"prev_{units['101']}": "0", f"curr_{units['101']}": "10",
                             f"prev_{units['102']}": "0", f"curr_{units['102']}": "2"})
    s.post("/admin/meters", {"period": "2026-09", "charge_type_id": cts["ค่าไฟฟ้า"],
                             f"prev_{units['101']}": "0", f"curr_{units['101']}": "100"})
    s.post("/admin/adhoc", {"period": "2026-09", "description": "ค่าซ่อม", "amount": "250", "unit_ids": [units["101"]]})

    r = s.post("/admin/billing", {"period": "2026-09"}, follow_redirects=True)
    assert "ยังไม่จดมิเตอร์" in r.get_data(as_text=True)
    with app.app_context():
        db = get_db()
        invs = db.execute("SELECT * FROM invoices").fetchall()
        assert [i["unit_no"] for i in invs] == ["101"]
        # น้ำ 10×16=160, ไฟ 100×8=800, ส่วนกลาง 250, ขยะ 20, ประกัน 10, ค่าซ่อม 250
        # + ค่ารักษามิเตอร์ 25
        assert invs[0]["total"] == 160 + 800 + 250 + 20 + 10 + 250 + 25
        assert invs[0]["invoice_no"] == "0001/09/2026"
        water = db.execute("SELECT * FROM invoice_items WHERE invoice_id=? AND description='ค่าน้ำประปา'",
                           (invs[0]["id"],)).fetchone()
        assert (water["meter_prev"], water["meter_curr"]) == (0, 10)

    # จดไฟห้อง 102 แล้วออกบิลซ้ำ -> ได้บิลห้อง 102 เพิ่ม ห้อง 101 ไม่ซ้ำ
    s.post("/admin/meters", {"period": "2026-09", "charge_type_id": cts["ค่าไฟฟ้า"],
                             f"prev_{units['102']}": "0", f"curr_{units['102']}": "50"})
    s.post("/admin/billing", {"period": "2026-09"})
    with app.app_context():
        db = get_db()
        inv102 = db.execute("SELECT * FROM invoices WHERE unit_no='102'").fetchone()
        # น้ำ 2 หน่วย เหมาจ่าย 65, ไฟ 400, ส่วนกลาง 250, ขยะ 20, ประกัน 10, ที่จอดรถ 500
        assert inv102["total"] == 65 + 400 + 250 + 20 + 10 + 500 + 25
        assert inv102["invoice_no"] == "0002/09/2026"
        assert db.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 2
        inv101 = db.execute("SELECT * FROM invoices WHERE unit_no='101'").fetchone()

    # รับชำระบางส่วน แล้วครบ
    s.post(f"/admin/invoices/{inv101['id']}/pay", {"amount": "300", "paid_at": "2026-09-05"})
    s.post(f"/admin/invoices/{inv101['id']}/pay", {"amount": "1215", "paid_at": "2026-10-06"})
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT status FROM invoices WHERE id=?", (inv101["id"],)).fetchone()[0] == "paid"
        receipts = [r[0] for r in db.execute("SELECT receipt_no FROM payments ORDER BY id")]
        assert receipts == ["0001/09/2026", "0001/10/2026"]

    # งวดถัดไป: เลขครั้งก่อนต้องดึงจากงวดก่อน, เลขบิลรันใหม่ตามเดือน, ไม่มีค่าปรับอัตโนมัติ
    page = client.get(f"/admin/meters?period=2026-10&charge_type_id={cts['ค่าน้ำประปา']}").get_data(as_text=True)
    assert f'name="prev_{units["101"]}" value="10"' in page
    for name in ("ค่าน้ำประปา", "ค่าไฟฟ้า"):
        s.post("/admin/meters", {"period": "2026-10", "charge_type_id": cts[name],
                                 f"prev_{units['101']}": "10", f"curr_{units['101']}": "20",
                                 f"prev_{units['102']}": "2", f"curr_{units['102']}": "60"})
    s.post("/admin/billing", {"period": "2026-10"})
    with app.app_context():
        db = get_db()
        oct_ = {r["unit_no"]: r for r in db.execute("SELECT * FROM invoices WHERE period='2026-10'")}
        assert oct_["101"]["invoice_no"] == "0001/10/2026"
        assert db.execute("SELECT COUNT(*) FROM invoice_items WHERE kind='penalty'").fetchone()[0] == 0
    inv_oct_102 = oct_["102"]

    # แอดมินกรอกเบี้ยปรับเอง (เบี้ยปรับ / เบี้ยปรับค่าน้ำ)
    s.post("/admin/penalties", {"period": "2026-10", f"p_{inv_oct_102['id']}_0": "100",
                                f"p_{inv_oct_102['id']}_1": "50"})
    with app.app_context():
        db = get_db()
        row = db.execute("SELECT * FROM invoices WHERE id=?", (inv_oct_102["id"],)).fetchone()
        assert row["total"] == inv_oct_102["total"] + 150
    # แก้เบี้ยปรับค่าน้ำเป็น 0 = ลบออก, เพิ่มรายการเองจากหน้าบิล
    s.post("/admin/penalties", {"period": "2026-10", f"p_{inv_oct_102['id']}_0": "100",
                                f"p_{inv_oct_102['id']}_1": ""})
    s.post(f"/admin/invoices/{inv_oct_102['id']}/items", {"description": "เบี้ยปรับค่าน้ำ", "amount": "30"})
    with app.app_context():
        db = get_db()
        row = db.execute("SELECT * FROM invoices WHERE id=?", (inv_oct_102["id"],)).fetchone()
        assert row["total"] == inv_oct_102["total"] + 130
        pens = dict(db.execute("SELECT description, amount FROM invoice_items WHERE invoice_id=? AND kind='penalty'",
                               (inv_oct_102["id"],)).fetchall())
        assert pens == {"เบี้ยปรับ": 100, "เบี้ยปรับค่าน้ำ": 30}
    page = client.get(f"/admin/invoices/{inv_oct_102['id']}").get_data(as_text=True)
    assert billing.bahttext(inv_oct_102["total"] + 130) in page

    # ยกเลิกบิล -> ออกบิลใหม่ได้ ด้วยเลขที่ถัดไป
    s.post(f"/admin/invoices/{inv_oct_102['id']}/void")
    s.post("/admin/billing", {"period": "2026-10"})
    with app.app_context():
        db = get_db()
        new = db.execute("SELECT * FROM invoices WHERE period='2026-10' AND unit_no='102' AND status!='void'").fetchall()
        assert len(new) == 1 and new[0]["invoice_no"] == "0003/10/2026"

    # ทุกหน้าของแอดมินเปิดได้
    for url in ["/admin/", "/admin/units", f"/admin/units/{units['101']}", "/admin/users", "/admin/charges",
                "/admin/charges/new", f"/admin/charges/{cts['ค่าไฟฟ้า']}/edit", "/admin/meters", "/admin/adhoc",
                "/admin/billing?period=2026-10", "/admin/invoices", "/admin/invoices?status=outstanding",
                f"/admin/invoices/{inv101['id']}", "/admin/invoices/print?period=2026-10", "/admin/reports?year=2026",
                "/admin/settings", "/admin/activity", "/admin/payments/1/receipt", "/admin/export/invoices.csv",
                "/admin/export/items.csv", "/admin/export/payments.csv", "/admin/backup", "/admin/units/import",
                "/admin/users/new", "/admin/penalties?period=2026-10", "/admin/payments/2/receipt",
                "/admin/charges/preview?method=meter_tiered&tiers=[{\"upto\":10,\"rate\":5}]&usage=12"]:
        assert client.get(url).status_code == 200, url

    # ลูกบ้าน: เห็นเฉพาะบิลห้องตัวเอง
    s.post("/admin/users/new", {"username": "room101", "password": "secret1", "role": "resident",
                                "unit_id": units["101"], "active": "1"})
    s.post("/logout")
    s.login("room101", "secret1")
    assert "0001/09/2026" in client.get("/my/").get_data(as_text=True)
    assert client.get(f"/my/invoices/{inv101['id']}").status_code == 200
    assert client.get(f"/my/invoices/{inv102['id']}").status_code == 404
    assert client.get("/admin/").status_code == 302


def test_cannot_edit_meter_after_invoiced(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "201", "area_sqm": "30", "active": "1"})
    with app.app_context():
        db = get_db()
        unit_id = db.execute("SELECT id FROM units").fetchone()[0]
        db.execute("UPDATE charge_types SET active=0 WHERE method LIKE 'meter%' AND name!='ค่าน้ำประปา'")
        db.commit()
        water = db.execute("SELECT id FROM charge_types WHERE name='ค่าน้ำประปา'").fetchone()[0]
    data = {"period": "2026-09", "charge_type_id": water, f"prev_{unit_id}": "0", f"curr_{unit_id}": "10"}
    s.post("/admin/meters", data)
    s.post("/admin/billing", {"period": "2026-09"})
    r = s.post("/admin/meters", {**data, f"curr_{unit_id}": "20"}, follow_redirects=True)
    assert "ต้องยกเลิกบิลก่อน" in r.get_data(as_text=True)


def test_generate_rooms_bulk_payment_and_receipt_print(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    # 198 ห้อง: ชั้น 1-9 ชั้นละ 22 ห้อง
    s.post("/admin/units/import", {"mode": "generate", "floor_from": "1", "floor_to": "9", "per_floor": "22",
                                   "digits": "2", "building": "A"})
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 198
        assert {"101", "122", "922"} <= {r[0] for r in db.execute("SELECT unit_no FROM units")}
        db.execute("UPDATE charge_types SET active=0 WHERE method LIKE 'meter%'")
        db.commit()
    s.post("/admin/billing", {"period": "2026-10"})
    with app.app_context():
        db = get_db()
        invs = db.execute("SELECT * FROM invoices ORDER BY unit_no").fetchall()
        assert len(invs) == 198 and invs[0]["total"] == 305
        assert invs[-1]["invoice_no"] == "0198/10/2026"

    form = {"period": "2026-10", "paid_at": "2026-10-05", "method": "เงินสด"}
    for inv in invs[:3]:
        form[f"pay_{inv['id']}"] = "1"
        form[f"amount_{inv['id']}"] = "305"
    form[f"pay_{invs[3]['id']}"] = "1"
    form[f"amount_{invs[3]['id']}"] = "100"   # ชำระบางส่วน
    form[f"amount_{invs[4]['id']}"] = "305"   # ไม่ได้ติ๊ก -> ไม่บันทึก
    s.post("/admin/payments/bulk", form)
    with app.app_context():
        db = get_db()
        rc = [r[0] for r in db.execute("SELECT receipt_no FROM payments ORDER BY id")]
        assert rc == ["0001/10/2026", "0002/10/2026", "0003/10/2026", "0004/10/2026"]
        statuses = [db.execute("SELECT status FROM invoices WHERE id=?", (i["id"],)).fetchone()[0] for i in invs[:5]]
        assert statuses == ["paid", "paid", "paid", "partial", "unpaid"]

    for url in ["/admin/payments/bulk?period=2026-10", "/admin/receipts/print?period=2026-10",
                "/admin/receipts/print?period=2026-10&by=paid&layout=half", "/admin/units/import"]:
        r = client.get(url)
        assert r.status_code == 200, url
    page = client.get("/admin/receipts/print?period=2026-10&layout=half").get_data(as_text=True)
    assert page.count('class="sheet-slot"') == 4 and "0004/10/2026" in page


def test_example_settings_migrate_and_meter_dates(app, client):
    with app.app_context():
        db = get_db()
        db.execute("UPDATE settings SET value='นิติบุคคลอาคารชุด ตัวอย่างคอนโด' WHERE key='condo_name'")
        db.execute("UPDATE settings SET value='' WHERE key='phone'")
        db.commit()
        from condo.db import init_db
        init_db(db)
        settings = dict(db.execute("SELECT key, value FROM settings").fetchall())
        assert settings["condo_name"] == "นิติบุคคลอาคารชุดเคหะชุมชนคลองจั่น 26"
        assert settings["phone"] == "02-3755395"
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/94", "active": "1"})
    with app.app_context():
        db = get_db()
        unit_id = db.execute("SELECT id FROM units").fetchone()[0]
        water = db.execute("SELECT id FROM charge_types WHERE name='ค่าน้ำประปา'").fetchone()[0]
        db.execute("UPDATE charge_types SET active=0 WHERE method LIKE 'meter%' AND id!=?", (water,))
        db.commit()
    for period, date_, prev, curr in (("2026-09", "2026-09-08", 0, 10), ("2026-10", "2026-10-08", 10, 25)):
        s.post("/admin/meters", {"period": period, "charge_type_id": water, "read_date": date_,
                                 f"prev_{unit_id}": prev, f"curr_{unit_id}": curr})
    s.post("/admin/billing", {"period": "2026-10"})
    with app.app_context():
        it = get_db().execute("SELECT * FROM invoice_items WHERE description='ค่าน้ำประปา'").fetchone()
        assert (it["meter_prev_date"], it["meter_curr_date"]) == ("2026-09-08", "2026-10-08")
        inv_id = it["invoice_id"]
    page = client.get(f"/admin/invoices/{inv_id}").get_data(as_text=True)
    assert "จดครั้งก่อน 8 ก.ย. 69" in page and "จดครั้งหลัง 8 ต.ค. 69" in page and "logo.png" in page


def test_owner_and_tenant_on_bill(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/94", "owner_name": "สมชาย เจ้าของ", "phone": "0811111111",
                                "tenant_name": "สมศรี ผู้เช่า", "tenant_phone": "0822222222", "active": "1"})
    s.post("/admin/units/import", {"csv_text": "26/95,26,3,30,มานะ,081,ปิติ,082\n26/96,26,3,30,ชูใจ,083\n"})
    with app.app_context():
        db = get_db()
        rows = {r["unit_no"]: r for r in db.execute("SELECT * FROM units")}
        assert (rows["26/94"]["tenant_name"], rows["26/94"]["tenant_phone"]) == ("สมศรี ผู้เช่า", "0822222222")
        assert rows["26/95"]["tenant_name"] == "ปิติ" and rows["26/96"]["tenant_name"] == ""
        db.execute("UPDATE charge_types SET active=0 WHERE method LIKE 'meter%'")
        db.commit()
    assert "สมศรี ผู้เช่า" in client.get("/admin/units?q=สมศรี").get_data(as_text=True)
    s.post("/admin/billing", {"period": "2026-10"})
    with app.app_context():
        inv = get_db().execute("SELECT * FROM invoices WHERE unit_no='26/94'").fetchone()
        assert (inv["owner_name"], inv["tenant_name"]) == ("สมชาย เจ้าของ", "สมศรี ผู้เช่า")
    page = client.get(f"/admin/invoices/{inv['id']}").get_data(as_text=True)
    assert "เจ้าของห้องชุด" in page and "ผู้เช่า" in page and "สมศรี ผู้เช่า" in page
    assert 'name="email"' not in client.get("/admin/units/new").get_data(as_text=True)


def test_sequential_rooms_khlong_chan_26(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/import", {"mode": "sequence", "prefix": "26/", "start_no": "1", "first_floor": "1",
                                   "building": "26", "floor_counts": "22,44,44,44,44"})
    with app.app_context():
        rows = get_db().execute("SELECT unit_no, floor FROM units ORDER BY length(unit_no), unit_no").fetchall()
    units = {r["unit_no"]: r["floor"] for r in rows}
    assert len(units) == 198
    assert (units["26/1"], units["26/22"], units["26/23"], units["26/66"]) == ("1", "1", "2", "2")
    assert (units["26/67"], units["26/110"], units["26/111"], units["26/155"], units["26/198"]) == ("3", "3", "4", "5", "5")
    assert [r["unit_no"] for r in rows][:3] == ["26/1", "26/2", "26/3"]
    page = client.get("/admin/units").get_data(as_text=True)
    assert page.index(">26/2<") < page.index(">26/10<") < page.index(">26/100<")


def test_bulk_delete_room_range(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/import", {"mode": "generate", "floor_from": "1", "floor_to": "8", "per_floor": "25",
                                   "digits": "2"})
    s.post("/admin/units/import", {"mode": "sequence", "prefix": "26/", "start_no": "1", "first_floor": "1",
                                   "floor_counts": "22,44,44,44,44"})
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 200 + 198
        db.execute("UPDATE charge_types SET active=0 WHERE method LIKE 'meter%'")
        db.commit()
        test_unit = db.execute("SELECT id FROM units WHERE unit_no='101'").fetchone()[0]
    s.post("/admin/billing", {"period": "2026-10"})  # ห้องทดลองมีบิลแล้ว
    page = client.get("/admin/units/bulk-delete?from=101&to=825").get_data(as_text=True)
    assert "พบ 200 ห้อง" in page and "26/1<" not in page
    s.post("/admin/units/bulk-delete", {"from": "101", "to": "825"})
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM units").fetchone()[0] == 398  # มีบิล ไม่ลบ
    s.post("/admin/units/bulk-delete", {"from": "101", "to": "825", "include_history": "1"})
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 198
        assert db.execute("SELECT COUNT(*) FROM units WHERE unit_no LIKE '26/%'").fetchone()[0] == 198
        assert db.execute("SELECT COUNT(*) FROM invoices WHERE unit_id=?", (test_unit,)).fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 198


def test_shop_charges_and_all_in_one_sheet(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/1", "unit_type": "room", "active": "1"})
    s.post("/admin/units/new", {"unit_no": "ร้าน 1", "unit_type": "shop", "tenant_name": "ร้านกาแฟ", "active": "1"})
    with app.app_context():
        db = get_db()
        ids = {r["unit_no"]: r["id"] for r in db.execute("SELECT * FROM units")}
        cts = {r["name"]: r for r in db.execute("SELECT * FROM charge_types")}
        # ห้องชุดไม่จดไฟในงวดนี้: ปิดค่าไฟห้องชุดไว้
        db.execute("UPDATE charge_types SET active=0 WHERE name='ค่าไฟฟ้า'")
        db.commit()
    assert cts["ค่าน้ำประปา"]["unit_type"] == "room" and cts["ค่าน้ำประปา (ร้านค้า)"]["unit_type"] == "shop"
    room, shop = ids["26/1"], ids["ร้าน 1"]
    w_room, w_shop, e_shop, rent = (cts[n]["id"] for n in ("ค่าน้ำประปา", "ค่าน้ำประปา (ร้านค้า)",
                                                          "ค่าไฟฟ้า (ร้านค้า)", "ค่าเช่าพื้นที่"))
    # หน้ากรอกรวม: ห้องชุด
    page = client.get("/admin/sheet?period=2026-10&type=room").get_data(as_text=True)
    assert "ค่าส่วนกลาง" in page and "ค่าเช่าพื้นที่" not in page and "ร้าน 1" not in page
    form = sheet_form(client, "/admin/sheet?period=2026-10&type=room")
    form.update({"read_date": "2026-10-08", f"prev_{w_room}_{room}": "100", f"curr_{w_room}_{room}": "103",
                 f"pen_1_{room}": "40", f"othd_{room}": "ค่าซ่อมก๊อก", f"oth_{room}": "150", "action": "bill"})
    s.post("/admin/sheet", form)
    # หน้ากรอกรวม: ร้านค้า
    page = client.get("/admin/sheet?period=2026-10&type=shop").get_data(as_text=True)
    assert "ค่าเช่าพื้นที่" in page and "ค่ารักษามิเตอร์" in page and "ค่าส่วนกลาง" not in page
    form = sheet_form(client, "/admin/sheet?period=2026-10&type=shop")
    form.update({"read_date": "2026-10-08", f"prev_{w_shop}_{shop}": "50", f"curr_{w_shop}_{shop}": "60",
                 f"prev_{e_shop}_{shop}": "1000", f"curr_{e_shop}_{shop}": "1200",
                 f"amt_{rent}_{shop}": "3500", "action": "bill"})
    s.post("/admin/sheet", form)
    with app.app_context():
        db = get_db()
        inv = {r["unit_no"]: r for r in db.execute("SELECT * FROM invoices")}
        # ห้อง: น้ำ 3 หน่วย เหมาจ่าย 65 + ส่วนกลาง 250 + ขยะ 20 + ประกัน 10 + เบี้ยปรับค่าน้ำ 40 + ค่าซ่อม 150
        assert inv["26/1"]["total"] == 65 + 25 + 250 + 20 + 10 + 40 + 150
        pen = db.execute("SELECT kind FROM invoice_items WHERE invoice_id=? AND description='เบี้ยปรับค่าน้ำ'",
                         (inv["26/1"]["id"],)).fetchone()
        assert pen["kind"] == "penalty"
        # ร้าน: เช่า 3500 + น้ำ 10×18 + รักษามิเตอร์ 25 + ไฟ 200×8
        assert inv["ร้าน 1"]["total"] == 3500 + 180 + 25 + 1600
        assert inv["ร้าน 1"]["tenant_name"] == "ร้านกาแฟ"
    # ค่าเช่าจำไว้ใช้เดือนถัดไป, เบี้ยปรับแก้ได้หลังออกบิล
    page = client.get("/admin/sheet?period=2026-11&type=shop").get_data(as_text=True)
    assert 'value="3500.00"' in page
    form = sheet_form(client, "/admin/sheet?period=2026-10&type=room")
    # หลังออกบิลแล้ว มีเบี้ยปรับเพิ่ม -> ออกเป็นบิลใบใหม่ (บิลเดิมไม่เปลี่ยน)
    form.update({f"pen_0_{room}": "100", "action": "bill"})
    s.post("/admin/sheet", form)
    with app.app_context():
        totals = [r[0] for r in get_db().execute("SELECT total FROM invoices WHERE unit_no='26/1' ORDER BY id")]
        assert totals == [560, 100]
    page = client.get(f"/admin/invoices/{inv['ร้าน 1']['id']}").get_data(as_text=True)
    assert "ร้านค้า" in page and "ค่ารักษามิเตอร์" in page


def test_printing_options(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/1", "active": "1"})
    with app.app_context():
        db = get_db()
        db.execute("UPDATE charge_types SET active=0 WHERE method LIKE 'meter%'")
        db.commit()
    s.post("/admin/billing", {"period": "2026-10"})
    with app.app_context():
        inv = get_db().execute("SELECT * FROM invoices").fetchone()
    # รับชำระ + พิมพ์ทันที -> ไปหน้าใบเสร็จพร้อม print=1
    r = s.post(f"/admin/invoices/{inv['id']}/pay", {"amount": "100", "paid_at": "2026-10-05", "print_receipt": "1"})
    assert "/admin/payments/" in r.headers["Location"] and "print=1" in r.headers["Location"]
    # รับชำระหลายห้อง + พิมพ์ทันที -> หน้าพิมพ์ใบเสร็จเฉพาะที่เพิ่งรับ
    r = s.post("/admin/payments/bulk", {"period": "2026-10", "paid_at": "2026-10-06", "method": "เงินสด",
                                        f"pay_{inv['id']}": "1", f"amount_{inv['id']}": "180",
                                        "print_receipt": "1", "layout": "half"})
    loc = r.headers["Location"]
    assert "/admin/receipts/print" in loc and "ids=" in loc and "print=1" in loc
    page = client.get(loc).get_data(as_text=True)
    assert page.count('class="sheet-slot"') == 1 and "0002/10/2026" in page
    assert 'id="print-modal"' in page
    # หน้าตั้งค่าเครื่องพิมพ์ ไฟล์ .bat และโหมดประหยัดหมึก
    assert "L3350" in client.get("/admin/printer").get_data(as_text=True)
    bat = client.get("/admin/printer/shortcut.bat")
    body = bat.get_data(as_text=True)
    assert bat.status_code == 200 and "--kiosk-printing" in body and "\r\n" in body and 'set "URL=http://localhost/"' in body
    assert client.get("/admin/printer/test?print=1").status_code == 200
    s.post("/admin/settings", {"condo_name": "x", "issue_day": "1", "due_days": "15", "print_mode": "eco"})
    with app.app_context():
        inv_id = get_db().execute("SELECT id FROM invoices").fetchone()[0]
    assert "bill--mono" in client.get(f"/admin/invoices/{inv_id}").get_data(as_text=True)


def test_receipts_always_black_and_white(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/1", "active": "1"})
    with app.app_context():
        db = get_db()
        db.execute("UPDATE charge_types SET active=0 WHERE method LIKE 'meter%'")
        db.commit()
    s.post("/admin/billing", {"period": "2026-10"})
    with app.app_context():
        inv_id = get_db().execute("SELECT id FROM invoices").fetchone()[0]
    s.post(f"/admin/invoices/{inv_id}/pay", {"amount": "280", "paid_at": "2026-10-05"})
    # ค่าเริ่มต้น: ใบแจ้งหนี้สี, ใบเสร็จขาวดำ
    assert "bill--mono" not in client.get(f"/admin/invoices/{inv_id}").get_data(as_text=True)
    assert "bill--mono" in client.get("/admin/payments/1/receipt").get_data(as_text=True)
    assert "bill--mono" in client.get("/admin/receipts/print?period=2026-10&layout=half").get_data(as_text=True)


def test_sheet_untick_items_per_room(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    for no in ("26/1", "26/2"):
        s.post("/admin/units/new", {"unit_no": no, "unit_type": "room", "active": "1"})
    with app.app_context():
        db = get_db()
        ids = {r["unit_no"]: r["id"] for r in db.execute("SELECT * FROM units")}
        cts = {r["name"]: r["id"] for r in db.execute("SELECT * FROM charge_types WHERE unit_type='room'")}
        # ค่าไฟห้องชุดปิดไว้ตั้งแต่แรก (จ่ายการไฟฟ้าเอง)
        assert db.execute("SELECT active FROM charge_types WHERE name='ค่าไฟฟ้า' AND unit_type='room'").fetchone() is None
    r1, r2, water, trash = ids["26/1"], ids["26/2"], cts["ค่าน้ำประปา"], cts["ค่าขยะ"]
    page = client.get("/admin/sheet?period=2026-10&type=room").get_data(as_text=True)
    assert "ค่าไฟฟ้า" not in page
    # ห้อง 26/1 จ่ายค่าน้ำมาแล้ว: เอาติ๊กค่าน้ำออก (ไม่ต้องจดมิเตอร์ก็ออกบิลได้), 26/2 ไม่เก็บค่าขยะ
    form = sheet_form(client, "/admin/sheet?period=2026-10&type=room")
    assert form[f"inc_{water}_{r1}"] == "1"
    del form[f"inc_{water}_{r1}"]
    del form[f"inc_{trash}_{r2}"]
    form.update({f"prev_{water}_{r2}": "0", f"curr_{water}_{r2}": "10", "action": "bill"})
    s.post("/admin/sheet", form)
    with app.app_context():
        db = get_db()
        inv = {r["unit_no"]: r for r in db.execute("SELECT * FROM invoices")}
        assert inv["26/1"]["total"] == 250 + 20 + 10 + 25     # ไม่มีค่าน้ำ
        assert inv["26/2"]["total"] == 250 + 160 + 10 + 25    # น้ำ 10 หน่วย × 16, ไม่มีค่าขยะ
        names = [r[0] for r in db.execute("SELECT description FROM invoice_items WHERE invoice_id=?", (inv["26/1"]["id"],))]
        assert "ค่าน้ำประปา" not in names
    # หลังออกบิล: ห้อง 26/2 ค้างแค่ค่าน้ำ -> เอาติ๊กส่วนกลาง/ประกันออก, ติ๊กค่าขยะกลับ
    form = sheet_form(client, "/admin/sheet?period=2026-10&type=room")
    assert f"inc_{trash}_{r2}" not in form and form[f"inc_{water}_{r2}"] == "1"
    del form[f"inc_{cts['ค่าส่วนกลาง']}_{r2}"]
    del form[f"inc_{cts['ค่าประกัน']}_{r2}"]
    form[f"inc_{trash}_{r2}"] = "1"
    form["action"] = "bill"
    s.post("/admin/sheet", form)
    with app.app_context():
        db = get_db()
        bills = db.execute("SELECT * FROM invoices WHERE unit_no='26/2' ORDER BY id").fetchall()
        row = bills[0]
        assert row["total"] == 160 + 25                     # ส่วนกลาง/ประกันถูกเอาออกจากบิลเดิม
        order = [r[0] for r in db.execute("SELECT description FROM invoice_items WHERE invoice_id=? ORDER BY sort_order",
                                          (row["id"],))]
        assert order == ["ค่าน้ำประปา", "ค่ารักษามิเตอร์"]
        assert len(bills) == 2 and bills[1]["total"] == 20    # ค่าขยะที่ติ๊กกลับ -> บิลใบใหม่
    # จ่ายแล้วบางส่วน: เอาออกจนยอดน้อยกว่าที่จ่าย -> ไม่ยอม
    s.post(f"/admin/invoices/{row['id']}/pay", {"amount": "170", "paid_at": "2026-10-05"})
    form = sheet_form(client, "/admin/sheet?period=2026-10&type=room")
    del form[f"inc_{water}_{r2}"]
    r = s.post("/admin/sheet", form, follow_redirects=True)
    assert "น้อยกว่าที่ชำระแล้ว" in r.get_data(as_text=True)
    with app.app_context():
        assert get_db().execute("SELECT total FROM invoices WHERE id=?", (row["id"],)).fetchone()[0] == 185


def test_meter_fee_for_rooms_and_reset_room(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    for no in ("26/1", "26/2", "26/3"):
        s.post("/admin/units/new", {"unit_no": no, "unit_type": "room", "owner_name": "ทดลอง", "active": "1"})
    with app.app_context():
        db = get_db()
        fee = db.execute("SELECT * FROM charge_types WHERE name='ค่ารักษามิเตอร์'").fetchone()
        assert fee["unit_type"] == "all" and fee["rate"] == 25
        ids = {r["unit_no"]: r["id"] for r in db.execute("SELECT * FROM units")}
        water = db.execute("SELECT id FROM charge_types WHERE name='ค่าน้ำประปา'").fetchone()[0]
    form = sheet_form(client, "/admin/sheet?period=2026-10&type=room")
    for no in ids:
        form.update({f"prev_{water}_{ids[no]}": "0", f"curr_{water}_{ids[no]}": "2"})
    form.update({f"pen_0_{ids['26/1']}": "50", "action": "bill"})
    s.post("/admin/sheet", form)
    with app.app_context():
        db = get_db()
        inv1 = db.execute("SELECT * FROM invoices WHERE unit_no='26/1'").fetchone()
        assert inv1["total"] == 250 + 65 + 25 + 20 + 10 + 50
    s.post(f"/admin/invoices/{inv1['id']}/pay", {"amount": "100", "paid_at": "2026-10-05"})
    # รีเซ็ต 26/1 ถึง 26/2 (เก็บห้องไว้ ล้างชื่อด้วย) -> 26/3 ไม่โดน
    page = client.get("/admin/units/bulk-delete?from=26/1&to=26/2").get_data(as_text=True)
    assert "พบ 2 ห้อง" in page
    s.post("/admin/units/bulk-delete", {"from": "26/1", "to": "26/2", "action": "reset", "clear_contacts": "1"})
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 3
        for no in ("26/1", "26/2"):
            uid = ids[no]
            for table in ("invoices", "meter_readings", "adhoc_charges"):
                assert db.execute(f"SELECT COUNT(*) FROM {table} WHERE unit_id=?", (uid,)).fetchone()[0] == 0, table
            assert db.execute("SELECT owner_name FROM units WHERE id=?", (uid,)).fetchone()[0] == ""
        assert db.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM invoices WHERE unit_id=?", (ids["26/3"],)).fetchone()[0] == 1
        assert db.execute("SELECT owner_name FROM units WHERE id=?", (ids["26/3"],)).fetchone()[0] == "ทดลอง"
    # รีเซ็ตทีละห้องจากหน้าห้อง
    s.post(f"/admin/units/{ids['26/3']}/reset", {})
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    # ออกบิลใหม่ เลขที่เริ่ม 0001 ใหม่
    form = sheet_form(client, "/admin/sheet?period=2026-10&type=room")
    for no in ids:
        form.update({f"prev_{water}_{ids[no]}": "0", f"curr_{water}_{ids[no]}": "5"})
    form["action"] = "bill"
    s.post("/admin/sheet", form)
    with app.app_context():
        nos = sorted(r[0] for r in get_db().execute("SELECT invoice_no FROM invoices"))
        assert nos == ["0001/10/2026", "0002/10/2026", "0003/10/2026"]


def test_daily_report(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    for no in ("26/1", "26/2"):
        s.post("/admin/units/new", {"unit_no": no, "unit_type": "room", "active": "1"})
    with app.app_context():
        db = get_db()
        db.execute("UPDATE charge_types SET active=0 WHERE method LIKE 'meter%'")
        db.commit()
    s.post("/admin/billing", {"period": "2026-10"})
    with app.app_context():
        invs = {r["unit_no"]: r for r in get_db().execute("SELECT * FROM invoices")}
    total = invs["26/1"]["total"]   # ส่วนกลาง 250 + รักษามิเตอร์ 25 + ขยะ 20 + ประกัน 10 = 305
    assert total == 305
    s.post(f"/admin/invoices/{invs['26/1']['id']}/pay", {"amount": "305", "paid_at": "2026-10-05", "method": "เงินสด"})
    s.post(f"/admin/invoices/{invs['26/2']['id']}/pay", {"amount": "152.50", "paid_at": "2026-10-05", "method": "โอนเงิน"})
    s.post(f"/admin/invoices/{invs['26/2']['id']}/pay", {"amount": "152.50", "paid_at": "2026-10-07", "method": "โอนเงิน"})
    page = client.get("/admin/reports/daily?date=2026-10-05").get_data(as_text=True)
    assert "457.50" in page                       # รับวันที่ 5 = 305 + 152.50
    assert "375.00" in page                       # ส่วนกลาง 250 + 125 (ครึ่งหนึ่ง)
    assert "เงินสด" in page and "โอนเงิน" in page
    csv_text = client.get("/admin/reports/daily?month=2026-10&export=csv").get_data(as_text=True)
    lines = csv_text.strip().splitlines()
    assert lines[0].lstrip("﻿").startswith("วันที่,จำนวนใบเสร็จ,ค่าส่วนกลาง")
    assert lines[1].startswith("2026-10-05,2,375.0") and lines[1].endswith(",457.5")
    assert lines[2].startswith("2026-10-07,1,125.0") and lines[2].endswith(",152.5")
    assert client.get("/admin/reports/daily").status_code == 200


def test_unit_history(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/1", "unit_type": "room", "owner_name": "สมชาย", "active": "1"})
    with app.app_context():
        db = get_db()
        uid = db.execute("SELECT id FROM units").fetchone()[0]
        water = db.execute("SELECT id FROM charge_types WHERE name='ค่าน้ำประปา'").fetchone()[0]
    for period, curr in (("2026-09", "3"), ("2026-10", "10")):
        form = sheet_form(client, f"/admin/sheet?period={period}&type=room")
        form.update({f"prev_{water}_{uid}": "0" if period == "2026-09" else "3", f"curr_{water}_{uid}": curr,
                     "action": "bill"})
        s.post("/admin/sheet", form)
    with app.app_context():
        sep = get_db().execute("SELECT * FROM invoices WHERE period='2026-09'").fetchone()
    s.post(f"/admin/invoices/{sep['id']}/pay", {"amount": str(sep["total"]), "paid_at": "2026-09-20"})
    part = client.get(f"/admin/units/{uid}/history?partial=1").get_data(as_text=True)
    assert "<html" not in part and "กันยายน 2569" in part and "ตุลาคม 2569" in part
    assert "ใช้น้ำประปา 3 หน่วย" in part and "ใช้น้ำประปา 7 หน่วย" in part
    assert "0001/09/2026" in part                     # เลขใบเสร็จของงวด ก.ย.
    assert "ค้างชำระ" in part and "112.00" in part     # น้ำ 7×16=112 อยู่ในงวด ต.ค.
    assert client.get(f"/admin/units/{uid}/history").status_code == 200
    assert "ประวัติรายเดือน" in client.get(f"/admin/units/{uid}").get_data(as_text=True)
    assert "data-history" in client.get("/admin/sheet?period=2026-10&type=room").get_data(as_text=True)
    assert "data-history" in client.get("/admin/units").get_data(as_text=True)


def test_arrears_advance_and_rebill_same_month(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/1", "unit_type": "room", "owner_name": "สมชาย", "active": "1"})
    with app.app_context():
        db = get_db()
        uid = db.execute("SELECT id FROM units").fetchone()[0]
        cts = {r["name"]: r["id"] for r in db.execute("SELECT * FROM charge_types WHERE active=1")}
    water, trash, common = cts["ค่าน้ำประปา"], cts["ค่าขยะ"], cts["ค่าส่วนกลาง"]
    fixed = (common, cts["ค่ารักษามิเตอร์"], trash, cts["ค่าประกัน"])   # 250 + 25 + 20 + 10 = 305 / เดือน

    # ค้าง 5 ปี (60 เดือน) ย้อนหลัง -> บิลเดียว
    page = client.get(f"/admin/units/{uid}/multi-bill?from=2021-10&to=2026-09").get_data(as_text=True)
    assert "60 เดือน" in page
    form = {"from": "2021-10", "to": "2026-09", "lump_description": "ค้างค่าน้ำเก่า", "lump_amount": "1000"}
    for ct in fixed:
        form[f"inc_{ct}"] = "1"
    form[f"monthly_{common}"] = "200"         # ค่าส่วนกลางสมัยก่อน 200 บาท
    s.post(f"/admin/units/{uid}/multi-bill", form)
    with app.app_context():
        db = get_db()
        arrears = db.execute("SELECT * FROM invoices").fetchone()
        assert (arrears["period"], arrears["period_to"]) == ("2021-10", "2026-09")
        assert arrears["total"] == 60 * (200 + 25 + 20 + 10) + 1000
    # เดือน ก.ย. 69 อยู่ในบิลค้างแล้ว -> ออกบิลรายเดือน ก.ย. ได้แค่ค่าน้ำ
    form = sheet_form(client, "/admin/sheet?period=2026-09&type=room")
    assert f"inc_{common}_{uid}" not in form           # แสดงเป็น "บิลแล้ว"
    form.update({f"prev_{water}_{uid}": "0", f"curr_{water}_{uid}": "10", "action": "bill"})
    s.post("/admin/sheet", form)
    with app.app_context():
        sep = get_db().execute("SELECT * FROM invoices WHERE period='2026-09' AND period_to IS NULL").fetchone()
        assert sep["total"] == 160

    # จ่ายล่วงหน้า 12 เดือน + รับชำระทันที
    s.post(f"/admin/units/{uid}/multi-bill", {"from": "2026-11", "to": "2027-10", **{f"inc_{ct}": "1" for ct in fixed},
                                             "pay_now": "1", "paid_at": "2026-10-11", "method": "เงินสด"})
    with app.app_context():
        db = get_db()
        adv = db.execute("SELECT * FROM invoices WHERE period='2026-11'").fetchone()
        assert adv["total"] == 12 * 305 and adv["status"] == "paid"
    # ขอล่วงหน้าซ้ำช่วงเดียวกัน -> ทุกเดือนบิลแล้ว ไม่มีอะไรให้ออก
    page = client.get(f"/admin/units/{uid}/multi-bill?from=2026-11&to=2027-10").get_data(as_text=True)
    assert "ข้าม 12 เดือนที่ออกบิลแล้ว" in page

    # ต.ค. 69: จ่ายค่าขยะก่อน -> ภายหลังมาจ่ายค่าน้ำ = บิลใบที่สองของเดือนเดียวกัน
    form = sheet_form(client, "/admin/sheet?period=2026-10&type=room")
    for ct in (water, common, cts["ค่ารักษามิเตอร์"], cts["ค่าประกัน"]):
        del form[f"inc_{ct}_{uid}"]
    form["action"] = "bill"
    s.post("/admin/sheet", form)
    with app.app_context():
        first = get_db().execute("SELECT * FROM invoices WHERE period='2026-10' ORDER BY id").fetchone()
        assert first["total"] == 20
    s.post(f"/admin/invoices/{first['id']}/pay", {"amount": "20", "paid_at": "2026-10-05"})
    form = sheet_form(client, "/admin/sheet?period=2026-10&type=room")
    form.update({f"inc_{water}_{uid}": "1", f"inc_{common}_{uid}": "1",
                 f"prev_{water}_{uid}": "10", f"curr_{water}_{uid}": "13", "action": "bill"})
    s.post("/admin/sheet", form)
    with app.app_context():
        bills = get_db().execute("SELECT * FROM invoices WHERE period='2026-10' ORDER BY id").fetchall()
        assert [b["total"] for b in bills] == [20, 65 + 250]
    # กดออกบิลซ้ำอีกรอบ -> ไม่มีบิลซ้ำ
    form = sheet_form(client, "/admin/sheet?period=2026-10&type=room")
    form["action"] = "bill"
    s.post("/admin/sheet", form)
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM invoices WHERE period='2026-10'").fetchone()[0] == 2

    # บิลที่ชำระแล้วยังแก้ไขได้: เพิ่มรายการ -> กลับเป็นชำระบางส่วน
    s.post(f"/admin/invoices/{first['id']}/items", {"description": "ค่าซ่อม", "amount": "50"})
    with app.app_context():
        row = get_db().execute("SELECT * FROM invoices WHERE id=?", (first["id"],)).fetchone()
        assert (row["total"], row["status"]) == (70, "partial")
    page = client.get(f"/admin/invoices/{adv['id']}").get_data(as_text=True)
    assert "bill-stamp" not in page and "พ.ย. 69 – ต.ค. 70" in page


def test_shops_section(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/1", "unit_type": "room", "active": "1"})
    r = s.post("/admin/units/new", {"unit_no": "ร้าน 1", "unit_type": "shop", "tenant_name": "ร้านกาแฟ",
                                    "tenant_phone": "0811111111", "active": "1"})
    assert r.headers["Location"].endswith("/admin/shops")
    page = client.get("/admin/shops").get_data(as_text=True)
    assert "ร้านค้าอาคาร" in page and "ร้าน 1" in page and "ร้านกาแฟ" in page and "26/1" not in page
    units_page = client.get("/admin/units").get_data(as_text=True)
    assert ">26/1<" in units_page and "ร้าน 1" not in units_page
    sheet = client.get("/admin/sheet?type=shop&period=2026-10").get_data(as_text=True)
    assert "มิเตอร์ไฟ / ค่าเช่าพื้นที่ / มิเตอร์น้ำ" in sheet and "26/1" not in sheet
    # คอลัมน์เรียง: ไฟ -> ค่าเช่า -> น้ำ
    head = sheet[sheet.index("<thead>"):sheet.index("</thead>")]
    i_e, i_r, i_w = (head.index(n) for n in ("ค่าไฟฟ้า (ร้านค้า)", "ค่าเช่าพื้นที่", "ค่าน้ำประปา (ร้านค้า)"))
    assert i_e < i_r < i_w
    room_sheet = client.get("/admin/sheet?period=2026-10").get_data(as_text=True)
    assert "กรอกรวมทุกรายการ (ห้องชุด)" in room_sheet and "ร้าน 1" not in room_sheet
    assert "บิลร้านค้าอาคาร" in client.get("/admin/invoices?type=shop").get_data(as_text=True)
    assert "รับชำระร้านค้าอาคาร" in client.get("/admin/payments/bulk?type=shop").get_data(as_text=True)
    assert "เพิ่มร้านค้าอาคาร" in client.get("/admin/units/new?type=shop").get_data(as_text=True)


def test_multi_bill_water_and_advance_months(app, client):
    from condo import billing as b
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/5", "unit_type": "room", "active": "1"})
    with app.app_context():
        db = get_db()
        uid = db.execute("SELECT id FROM units").fetchone()[0]
        cts = {r["name"]: r["id"] for r in db.execute("SELECT * FROM charge_types WHERE active=1")}
    water = cts["ค่าน้ำประปา"]
    fixed = (cts["ค่าส่วนกลาง"], cts["ค่ารักษามิเตอร์"], cts["ค่าขยะ"], cts["ค่าประกัน"])
    cur = b.current_period()

    # ค้างย้อนหลัง 12 เดือน พร้อมค่าน้ำตามเลขมาตร: 100 -> 160 = 60 หน่วย × 16 = 960 (ขั้นต่ำ 65×12 = 780)
    p_from, p_to = b.add_months(cur, -12), b.add_months(cur, -1)
    page = client.get(f"/admin/units/{uid}/multi-bill?from={p_from}&to={p_to}").get_data(as_text=True)
    assert "ค่าน้ำประปา" in page and f'name="curr_{water}"' in page
    s.post(f"/admin/units/{uid}/multi-bill", {"from": p_from, "to": p_to, f"inc_{water}": "1",
                                              f"prev_{water}": "100", f"curr_{water}": "160"})
    with app.app_context():
        db = get_db()
        inv = db.execute("SELECT * FROM invoices ORDER BY id DESC").fetchone()
        assert inv["total"] == 960
        item = db.execute("SELECT * FROM invoice_items WHERE invoice_id=?", (inv["id"],)).fetchone()
        assert (item["meter_prev"], item["meter_curr"], item["quantity"]) == (100, 160, 60)
        # เก็บเลขมาตรไว้ เดือนนี้เลขครั้งก่อนเริ่มที่ 160
        assert db.execute("SELECT curr_reading FROM meter_readings WHERE unit_id=? AND period=?",
                          (uid, p_to)).fetchone()[0] == 160
    form = sheet_form(client, f"/admin/sheet?period={cur}&type=room")
    assert form[f"prev_{water}_{uid}"] == "160"
    # ใช้น้อย -> คิดขั้นต่ำต่อเดือน
    s.post(f"/admin/units/{uid}/multi-bill", {"from": b.add_months(cur, -24), "to": b.add_months(cur, -13),
                                              f"inc_{water}": "1", f"prev_{water}": "0", f"curr_{water}": "5"})
    with app.app_context():
        assert get_db().execute("SELECT total FROM invoices ORDER BY id DESC").fetchone()[0] == 65 * 12

    # เดือนนี้ออกบิลรายเดือนไปแล้ว -> จ่ายล่วงหน้า 4 เดือน ต้องได้ 4 เดือน (เริ่มเดือนหน้า)
    form = sheet_form(client, f"/admin/sheet?period={cur}&type=room")
    form.update({f"curr_{water}_{uid}": "170", "action": "bill"})
    s.post("/admin/sheet", form)
    page = client.get(f"/admin/units/{uid}/multi-bill?ahead=4").get_data(as_text=True)
    nxt, last = b.add_months(cur, 1), b.add_months(cur, 4)
    assert f"{b.period_label(nxt)} – {b.period_label(last)} (4 เดือน)" in page
    s.post(f"/admin/units/{uid}/multi-bill", {"from": nxt, "to": last, **{f"inc_{ct}": "1" for ct in fixed},
                                              f"inc_{water}": "1", f"monthly_{water}": "65"})
    with app.app_context():
        adv = get_db().execute("SELECT * FROM invoices ORDER BY id DESC").fetchone()
        assert (adv["period"], adv["period_to"]) == (nxt, last)
        assert adv["total"] == 4 * 305 + 4 * 65
    # เดือนที่จ่ายล่วงหน้าแล้ว ค่าน้ำไม่ถูกเก็บซ้ำในบิลรายเดือน
    form = sheet_form(client, f"/admin/sheet?period={nxt}&type=room")
    assert f"curr_{water}_{uid}" not in form


def test_multi_bill_different_months_per_charge(app, client):
    """ค้างคนละเดือน: ค่าส่วนกลางค้างตั้งแต่ พ.ค. ค่าน้ำค้าง ส.ค. ค่าขยะ/ค่าประกันค้างตั้งแต่ เม.ย. — ออกในบิลเดียว"""
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/7", "unit_type": "room", "active": "1"})
    with app.app_context():
        db = get_db()
        uid = db.execute("SELECT id FROM units").fetchone()[0]
        cts = {r["name"]: r["id"] for r in db.execute("SELECT * FROM charge_types WHERE active=1")}
    common, water, garbage, insurance = (cts["ค่าส่วนกลาง"], cts["ค่าน้ำประปา"], cts["ค่าขยะ"], cts["ค่าประกัน"])
    page = client.get(f"/admin/units/{uid}/multi-bill?from=2026-04&to=2026-09"
                      f"&lf_{common}=2026-05&lf_{water}=2026-08&lt_{water}=2026-08").get_data(as_text=True)
    assert f'name="lf_{common}" value="2026-05"' in page and f'name="lt_{water}" value="2026-08"' in page
    assert f'name="lf_{garbage}" value="2026-04"' in page
    s.post(f"/admin/units/{uid}/multi-bill", {
        "from": "2026-04", "to": "2026-09",
        f"inc_{common}": "1", f"lf_{common}": "2026-05", f"lt_{common}": "2026-09",
        f"inc_{water}": "1", f"lf_{water}": "2026-08", f"lt_{water}": "2026-08", f"monthly_{water}": "65",
        f"inc_{garbage}": "1", f"lf_{garbage}": "2026-04", f"lt_{garbage}": "2026-09",
        f"inc_{insurance}": "1", f"lf_{insurance}": "2026-04", f"lt_{insurance}": "2026-09",
    })
    with app.app_context():
        db = get_db()
        inv = db.execute("SELECT * FROM invoices ORDER BY id DESC").fetchone()
        assert (inv["period"], inv["period_to"]) == ("2026-04", "2026-09")
        items = {r["charge_type_id"]: r for r in db.execute("SELECT * FROM invoice_items WHERE invoice_id=?",
                                                             (inv["id"],))}
        assert (items[common]["period_from"], items[common]["period_to"], items[common]["amount"]) == \
            ("2026-05", "2026-09", 5 * 250)
        assert (items[water]["period_from"], items[water]["period_to"], items[water]["amount"]) == \
            ("2026-08", "2026-08", 65)
        assert (items[garbage]["period_from"], items[garbage]["amount"]) == ("2026-04", 6 * 20)
        assert (items[insurance]["period_from"], items[insurance]["amount"]) == ("2026-04", 6 * 10)
        assert inv["total"] == 5 * 250 + 65 + 6 * 20 + 6 * 10
    # ค่าส่วนกลางเดือน เม.ย. และค่าน้ำเดือนอื่นยังไม่ถูกเก็บ ออกบิลทีหลังได้
    page = client.get(f"/admin/units/{uid}/multi-bill?from=2026-04&to=2026-09").get_data(as_text=True)
    with app.app_context():
        from condo.views_admin import multi_bill_lines
        from condo import billing as b
        db = get_db()
        unit = db.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
        lines = {l["ct"]["id"]: l for l in multi_bill_lines(db, unit, b.months_between("2026-04", "2026-09"))}
        assert lines[common]["months"] == ["2026-04"]
        assert lines[water]["months"] == ["2026-04", "2026-05", "2026-06", "2026-07", "2026-09"]
        assert lines[garbage]["months"] == []


def _room_with_charges(app, s, unit_no):
    s.post("/admin/units/new", {"unit_no": unit_no, "unit_type": "room", "active": "1"})
    with app.app_context():
        db = get_db()
        uid = db.execute("SELECT id FROM units WHERE unit_no=?", (unit_no,)).fetchone()[0]
        cts = {r["name"]: r["id"] for r in db.execute("SELECT * FROM charge_types WHERE active=1")}
    return uid, cts


def test_multi_bill_includes_months_unticked_from_monthly_bill(app, client):
    """ต.ค. เคยถูกติ๊กออกจากบิลรายเดือน (bill_exclusions) -> เลือก ก.ค.–ต.ค. ต้องได้ครบ 4 เดือน ไม่ต้องรีเซ็ตห้อง"""
    s = Session(client)
    s.login("admin", "admin123")
    uid, cts = _room_with_charges(app, s, "26/185")
    fixed = [cts[n] for n in ("ค่าส่วนกลาง", "ค่ารักษามิเตอร์", "ค่าขยะ", "ค่าประกัน")]
    with app.app_context():
        db = get_db()
        for ct in cts.values():
            db.execute("INSERT INTO bill_exclusions (unit_id, period, charge_type_id) VALUES (?,?,?)", (uid, "2026-10", ct))
        db.commit()
    page = client.get(f"/admin/units/{uid}/multi-bill?from=2026-07&to=2026-10").get_data(as_text=True)
    assert "เดือนที่เคยเอาออกจากบิลรายเดือน" in page
    s.post(f"/admin/units/{uid}/multi-bill", {"from": "2026-07", "to": "2026-10", **{f"inc_{c}": "1" for c in fixed},
                                              f"inc_{cts['ค่าน้ำประปา']}": "1", f"monthly_{cts['ค่าน้ำประปา']}": "65"})
    with app.app_context():
        db = get_db()
        inv = db.execute("SELECT * FROM invoices ORDER BY id DESC").fetchone()
        assert (inv["period"], inv["period_to"]) == ("2026-07", "2026-10")
        assert inv["total"] == 4 * (250 + 65 + 25 + 20 + 10)
        assert db.execute("SELECT COUNT(*) FROM bill_exclusions WHERE unit_id=? AND charge_type_id IN (?,?,?,?)",
                          (uid, *fixed)).fetchone()[0] == 0


def test_multi_bill_merges_unpaid_monthly_bill(app, client):
    """ต.ค. ออกบิลรายเดือนไปแล้วแต่ยังไม่จ่าย -> ลูกบ้านจ่าย ก.ค.–ต.ค. รวมเป็นบิล/ใบเสร็จใบเดียว"""
    from condo import billing as b
    s = Session(client)
    s.login("admin", "admin123")
    uid, cts = _room_with_charges(app, s, "26/185")
    fixed = [cts[n] for n in ("ค่าส่วนกลาง", "ค่ารักษามิเตอร์", "ค่าขยะ", "ค่าประกัน")]
    with app.app_context():
        db = get_db()
        unit = db.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
        ct_rows = db.execute("SELECT * FROM charge_types WHERE id IN (?,?,?,?)", fixed).fetchall()
        items = [b.charge_item(db, ct, unit, "2026-10", b.load_selections(db)) for ct in ct_rows]
        old_id, old_no = b.create_invoice(db, unit, "2026-10", items, {}, "2026-11-01", "2026-11-15")
        db.commit()
    page = client.get(f"/admin/units/{uid}/multi-bill?from=2026-07&to=2026-10").get_data(as_text=True)
    assert f'name="merge_{old_id}"' in page and old_no in page
    s.post(f"/admin/units/{uid}/multi-bill", {"from": "2026-07", "to": "2026-10", **{f"inc_{c}": "1" for c in fixed},
                                              f"merge_{old_id}": "1", "pay_now": "1", "paid_at": "2026-11-13",
                                              "method": "เงินสด"})
    with app.app_context():
        db = get_db()
        inv = db.execute("SELECT * FROM invoices ORDER BY id DESC").fetchone()
        assert (inv["period"], inv["period_to"], inv["status"]) == ("2026-07", "2026-10", "paid")
        assert inv["total"] == 4 * (250 + 25 + 20 + 10)
        assert db.execute("SELECT status FROM invoices WHERE id=?", (old_id,)).fetchone()[0] == "void"
        descs = [r[0] for r in db.execute("SELECT description FROM invoice_items WHERE invoice_id=?", (inv["id"],))]
        assert "ค่าส่วนกลาง (ตุลาคม 2569)" in descs
        assert db.execute("SELECT COUNT(*) FROM payments WHERE invoice_id=?", (inv["id"],)).fetchone()[0] == 1
    # ต.ค. ยังนับว่าออกบิลแล้ว ไม่ถูกเก็บซ้ำ
    page = client.get(f"/admin/units/{uid}/multi-bill?from=2026-07&to=2026-10").get_data(as_text=True)
    assert "ไม่มีเดือนที่ต้องเก็บ" in page


def test_multi_bill_penalties(app, client):
    from condo import billing as b
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/7", "unit_type": "room", "active": "1"})
    with app.app_context():
        db = get_db()
        uid = db.execute("SELECT id FROM units").fetchone()[0]
        common = db.execute("SELECT id FROM charge_types WHERE name='ค่าส่วนกลาง'").fetchone()[0]
    cur = b.current_period()
    p_from, p_to = b.add_months(cur, -3), b.add_months(cur, -1)
    page = client.get(f"/admin/units/{uid}/multi-bill?from={p_from}&to={p_to}").get_data(as_text=True)
    assert 'name="pen_0"' in page and "เบี้ยปรับค่าน้ำ" in page
    s.post(f"/admin/units/{uid}/multi-bill", {"from": p_from, "to": p_to, f"inc_{common}": "1",
                                              "pen_0": "150", "pen_1": "30"})
    with app.app_context():
        db = get_db()
        inv = db.execute("SELECT * FROM invoices").fetchone()
        assert inv["total"] == 3 * 250 + 150 + 30
        pens = dict(db.execute("SELECT description, amount FROM invoice_items WHERE invoice_id=? AND kind='penalty'",
                               (inv["id"],)).fetchall())
        assert pens == {"เบี้ยปรับ": 150, "เบี้ยปรับค่าน้ำ": 30}


def test_name_edit_report_compact_and_shop_reset(app, client):
    from condo import billing as b
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/9", "unit_type": "room", "active": "1",
                                "owner_name": "นางสาวเครือวัลย์ เอี่ยมเกตุแก้วยาวมากมาก"})
    s.post("/admin/units/new", {"unit_no": "ร้าน 1", "unit_type": "shop", "tenant_name": "ร้านกาแฟ", "active": "1"})
    with app.app_context():
        db = get_db()
        ids = {r["unit_no"]: r["id"] for r in db.execute("SELECT * FROM units")}
        common = db.execute("SELECT id FROM charge_types WHERE name='ค่าส่วนกลาง'").fetchone()[0]
        rent = db.execute("SELECT id FROM charge_types WHERE name='ค่าเช่าพื้นที่'").fetchone()[0]
    cur = b.current_period()
    s.post(f"/admin/units/{ids['26/9']}/multi-bill", {"from": b.add_months(cur, -3), "to": b.add_months(cur, -1),
                                                      f"inc_{common}": "1", "pay_now": "1", "paid_at": "2026-10-16"})
    # แก้ชื่อให้สั้นลง -> บิลเดิมและรายงานใช้ชื่อใหม่
    s.post(f"/admin/units/{ids['26/9']}/edit", {"unit_no": "26/9", "unit_type": "room", "owner_name": "คุณเครือวัลย์",
                                                "active": "1"})
    with app.app_context():
        assert get_db().execute("SELECT owner_name FROM invoices WHERE unit_id=?", (ids["26/9"],)).fetchone()[0] \
            == "คุณเครือวัลย์"
    page = client.get("/admin/reports/daily?date=2026-10-16").get_data(as_text=True)
    assert "คุณเครือวัลย์" in page and "ยาวมากมาก" not in page and 'class="small name-cell"' in page
    # บิลหลายเดือนรวมในหัวข้อ "ค่าส่วนกลาง" ไม่แยกบรรทัดตามช่วงเดือน
    assert "<td>ค่าส่วนกลาง</td>" in page and "ค่าส่วนกลาง (" not in page.split("รับเงินแยกตามรายการ")[1].split("</table>")[0]

    # ร้านค้า: กรอกค่าเช่าแล้วรีเซ็ตทั้งหมด -> ค่าเช่าและบิลหายหมด
    form = sheet_form(client, f"/admin/sheet?period={cur}&type=shop")
    form.update({f"amt_{rent}_{ids['ร้าน 1']}": "3000", "action": "bill"})
    with app.app_context():
        meters = [r[0] for r in get_db().execute("SELECT id FROM charge_types WHERE unit_type='shop'"
                                                  " AND method LIKE 'meter%'")]
    for ct in meters:   # เดือนนี้ยังไม่จดมิเตอร์ร้าน -> ไม่เก็บค่าน้ำ/ไฟ
        form.pop(f"inc_{ct}_{ids['ร้าน 1']}", None)
    s.post("/admin/sheet", form)
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM invoices WHERE unit_id=?", (ids["ร้าน 1"],)).fetchone()[0] == 1
    assert "รีเซ็ตข้อมูลร้านค้าทั้งหมด" in client.get("/admin/shops").get_data(as_text=True)
    s.post("/admin/shops/reset", {"clear_rent": "1"})
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) FROM invoices WHERE unit_id=?", (ids["ร้าน 1"],)).fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM charge_type_units WHERE unit_id=?", (ids["ร้าน 1"],)).fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM invoices WHERE unit_id=?", (ids["26/9"],)).fetchone()[0] == 1


def test_expenses_and_income_expense_summary(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "26/1", "unit_type": "room", "active": "1"})
    with app.app_context():
        db = get_db()
        db.execute("UPDATE charge_types SET active=0 WHERE method LIKE 'meter%'")
        db.commit()
    s.post("/admin/billing", {"period": "2026-10"})
    with app.app_context():
        inv = get_db().execute("SELECT * FROM invoices").fetchone()
    s.post(f"/admin/invoices/{inv['id']}/pay", {"amount": "305", "paid_at": "2026-10-05"})
    # รายจ่าย
    s.post("/admin/expenses", {"expense_date": "2026-10-05", "category": "common", "item": "ค่าไฟฟ้าส่วนกลาง",
                               "amount": "1200", "payee": "กฟน."})
    s.post("/admin/expenses", {"expense_date": "2026-10-20", "category": "special", "item": "ค่าซ่อมแซม",
                               "amount": "500", "description": "ซ่อมปั๊มน้ำ"})
    s.post("/admin/expenses", {"expense_date": "2025-12-31", "category": "common", "item": "ค่าทำความสะอาด",
                               "amount": "300"})
    r = s.post("/admin/expenses", {"expense_date": "2026-10-20", "category": "common", "item": "", "amount": "10"},
               follow_redirects=True)
    assert "กรุณากรอกรายการ" in r.get_data(as_text=True)
    page = client.get("/admin/expenses?month=2026-10").get_data(as_text=True)
    assert "ค่าไฟฟ้าส่วนกลาง" in page and "ซ่อมปั๊มน้ำ" in page and "1,700.00" in page
    # สรุปรายวัน / รายเดือน / รายปี
    day = client.get("/admin/expenses/summary?view=day&month=2026-10").get_data(as_text=True)
    assert "5 ตุลาคม 2569" in day and "-895.00" in day and "-1,395.00" in day     # 305 - 1200 - 500
    month = client.get("/admin/expenses/summary?view=month&year=2026").get_data(as_text=True)
    assert "ตุลาคม 2569" in month and "1,200.00" in month and "500.00" in month
    year = client.get("/admin/expenses/summary?view=year").get_data(as_text=True)
    assert "พ.ศ. 2568" in year and "พ.ศ. 2569" in year
    csv_text = client.get("/admin/expenses/summary?view=day&month=2026-10&export=csv").get_data(as_text=True)
    assert "2026-10-05,305.0,1200.0,0.0,1200.0,-895.0" in csv_text
    # รายงานรายวันมีรายจ่าย + คงเหลือสุทธิ
    daily = client.get("/admin/reports/daily?date=2026-10-05").get_data(as_text=True)
    assert "รายจ่ายวันนี้ (1)" in daily and "-895.00" in daily
    # แก้ไข / ลบ
    with app.app_context():
        eid = get_db().execute("SELECT id FROM expenses WHERE item='ค่าซ่อมแซม'").fetchone()[0]
    s.post(f"/admin/expenses/{eid}/edit", {"expense_date": "2026-10-20", "category": "special", "item": "ค่าซ่อมแซม",
                                           "amount": "650"})
    with app.app_context():
        assert get_db().execute("SELECT amount FROM expenses WHERE id=?", (eid,)).fetchone()[0] == 650
    s.post(f"/admin/expenses/{eid}/delete", {})
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 2


def test_shop_rent_tickable_in_multi_bill_and_sheet(app, client):
    from condo import billing as b
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/new", {"unit_no": "ร้าน 2", "unit_type": "shop", "tenant_name": "ร้านข้าว", "active": "1"})
    with app.app_context():
        db = get_db()
        uid = db.execute("SELECT id FROM units").fetchone()[0]
        rent = db.execute("SELECT id FROM charge_types WHERE name='ค่าเช่าพื้นที่'").fetchone()[0]
    cur = b.current_period()
    # ยังไม่เคยกรอกค่าเช่า -> ในหน้าค้างย้อนหลัง/จ่ายล่วงหน้า ต้องติ๊กได้
    page = client.get(f"/admin/units/{uid}/multi-bill?ahead=3").get_data(as_text=True)
    row = page[page.index(f'name="inc_{rent}"') - 10: page.index(f'name="inc_{rent}"') + 120]
    assert "disabled" not in row
    p_from, p_to = cur, b.add_months(cur, 2)
    s.post(f"/admin/units/{uid}/multi-bill", {"from": p_from, "to": p_to, f"inc_{rent}": "1", f"monthly_{rent}": "4000"})
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT total FROM invoices").fetchone()[0] == 12000
        assert db.execute("SELECT amount_override FROM charge_type_units WHERE unit_id=?", (uid,)).fetchone()[0] == 4000
    # หน้ามิเตอร์ไฟ/ค่าเช่า/มิเตอร์น้ำ: ช่องค่าเช่าแสดงยอดที่จำไว้ (เดือนถัดจากที่จ่ายล่วงหน้า)
    form = sheet_form(client, f"/admin/sheet?type=shop&period={b.add_months(cur, 3)}")
    assert form[f"amt_{rent}_{uid}"] == "4000.00" and form[f"inc_{rent}_{uid}"] == "1"


def test_water_usage_month_note(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/import", {"csv_text": "26/1,A,1,30,สมชาย,081\n"})
    with app.app_context():
        db = get_db()
        uid = db.execute("SELECT id FROM units").fetchone()[0]
        water = db.execute("SELECT id FROM charge_types WHERE unit_type='room' AND name LIKE 'ค่าน้ำ%'").fetchone()[0]
    # ค่าเริ่มต้น: งวดบิล = เดือนที่ใช้น้ำ (กรอกงวดตุลาคม ออกบิลต้นพฤศจิกายน)
    form = sheet_form(client, "/admin/sheet?period=2026-11&type=room")
    assert form["usage_month"] == "2026-11"
    form["usage_month"] = "2026-10"  # เลือกเดือนเองได้
    form.update({f"curr_{water}_{uid}": "10", "action": "bill"})
    form.pop("_csrf", None)
    s.post("/admin/sheet", form)
    with app.app_context():
        db = get_db()
        item = db.execute("SELECT * FROM invoice_items WHERE charge_type_id=?", (water,)).fetchone()
        assert item["note"] == "ใช้น้ำเดือน ตุลาคม 2569"
        inv_id = item["invoice_id"]
    assert "หมายเหตุ: ใช้น้ำเดือน ตุลาคม 2569" in client.get(f"/admin/invoices/{inv_id}").get_data(as_text=True)
    # แอดมินแก้เดือนเองทีละบิล (เลือกเดือน หรือพิมพ์ข้อความเอง)
    s.post(f"/admin/invoice-items/{item['id']}/note", {"month": "2026-09", "note": ""})
    with app.app_context():
        assert get_db().execute("SELECT note FROM invoice_items WHERE id=?", (item["id"],)).fetchone()[0] \
            == "ใช้น้ำเดือน กันยายน 2569"
    s.post(f"/admin/invoice-items/{item['id']}/note", {"note": "ค่าน้ำ ก.ย.-ต.ค. 69"})
    with app.app_context():
        assert get_db().execute("SELECT note FROM invoice_items WHERE id=?", (item["id"],)).fetchone()[0] \
            == "ค่าน้ำ ก.ย.-ต.ค. 69"
    # เว้นว่างตอนออกบิล = ไม่แสดงหมายเหตุ
    with app.app_context():
        from condo import billing as b
        db = get_db()
        db.execute("INSERT INTO meter_readings (charge_type_id, unit_id, period, prev_reading, curr_reading)"
                   " VALUES (?,?,?,?,?)", (water, uid, "2026-12", 10, 20))
        b.generate_invoices(db, "2026-12", {}, usage_period=None)
        assert db.execute("SELECT ii.note FROM invoice_items ii JOIN invoices i ON i.id=ii.invoice_id"
                          " WHERE i.period='2026-12' AND charge_type_id=?", (water,)).fetchone()[0] in ("", None)


def test_debt_restructure_plan(app, client):
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/import", {"csv_text": "26/5,A,1,30,สมศรี,081\n"})
    with app.app_context():
        from condo import billing as b
        db = get_db()
        uid = db.execute("SELECT id FROM units").fetchone()[0]
        unit = db.execute("SELECT * FROM units").fetchone()
        item = lambda amt: {"charge_type_id": None, "description": "ค่าส่วนกลาง", "detail": "", "quantity": 1,
                            "unit_label": "", "unit_price": amt, "amount": amt, "vat_amount": 0.0, "sort_order": 1,
                            "kind": "manual"}
        for per in ("2026-01", "2026-02", "2026-03"):
            b.create_invoice(db, unit, per, [item(300.0)], {}, f"{per}-01", f"{per}-15")
        db.commit()
    assert "26/5" in client.get("/admin/debts").get_data(as_text=True)
    form = {"unit_id": uid, "installments": "4", "start_period": "2026-11", "lump_amount": "500",
            "discount": "100", "agreement_date": "2026-11-07"}
    with app.app_context():
        for i in get_db().execute("SELECT id FROM invoices"):
            form[f"inv_{i[0]}"] = "1"
    r = s.post("/admin/debts/new", form)
    plan_url = r.headers["Location"]
    with app.app_context():
        db = get_db()
        plan = db.execute("SELECT * FROM debt_plans").fetchone()
        assert plan["total"] == 1300 and plan["monthly"] == 325  # 900 + ยกมา 500 - ส่วนลด 100
        assert db.execute("SELECT COUNT(*) FROM debt_plan_invoices").fetchone()[0] == 4
    page = client.get(plan_url).get_data(as_text=True)
    assert "1,300.00" in page and "ตารางผ่อน" in page
    # ผ่อนงวดแรก 325: ตัดบิลเก่าสุด (300) ก่อน แล้วบิลถัดไป 25 → ได้ใบเสร็จ 2 ใบ
    s.post(f"/admin/debts/{plan['id']}/pay", {"amount": "325", "paid_at": "2026-11-07", "method": "เงินสด"})
    with app.app_context():
        db = get_db()
        pays = db.execute("SELECT amount, note FROM payments ORDER BY id").fetchall()
        assert [p["amount"] for p in pays] == [300, 25]
        assert pays[0]["note"].startswith("ผ่อนประนอมหนี้ งวดที่ 1/4")
    assert client.get(f"/admin/debts/{plan['id']}/print").status_code == 200
    s.post(f"/admin/debts/{plan['id']}/pay", {"amount": "975", "paid_at": "2026-11-08", "method": "เงินสด"})
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT status FROM debt_plans").fetchone()[0] == "done"
        assert not db.execute("SELECT 1 FROM invoices WHERE status!='paid'").fetchone()


def test_work_period_remembered_and_zero_water(app, client):
    from condo import billing as b
    s = Session(client)
    s.login("admin", "admin123")
    # ค่าเริ่มต้นเปิดมาที่งวดเดือนที่แล้ว (ใช้น้ำเดือนที่แล้ว ออกบิลเดือนนี้)
    assert f'name="period" value="{b.add_months(b.current_period(), -1)}"' in client.get("/admin/sheet").get_data(as_text=True)
    client.get("/admin/work-period?period=2026-08&next=/admin/sheet")
    assert 'value="2026-08"' in client.get("/admin/billing").get_data(as_text=True)
    assert b.billing_dates("2026-10", {})[0] == "2026-11-01"


def test_daily_report_lists_every_receipt_and_backdated_ones(app, client):
    from flask import g
    from condo import billing as b
    from condo.views_admin import record_payment
    s = Session(client)
    s.login("admin", "admin123")
    for n in range(1, 4):
        s.post("/admin/units/new", {"unit_no": f"26/{n}", "unit_type": "room", "active": "1"})
    today = __import__("datetime").date.today().isoformat()
    with app.test_request_context():
        db = get_db()
        g.user = db.execute("SELECT * FROM users").fetchone()
        ct = db.execute("SELECT * FROM charge_types WHERE name='ค่าส่วนกลาง'").fetchone()
        for i, unit in enumerate(db.execute("SELECT * FROM units ORDER BY id").fetchall()):
            iid, _ = b.create_invoice(db, unit, "2026-10", [b.charge_item(db, ct, unit, "2026-10", b.load_selections(db))],
                                      {}, today, today)
            inv = db.execute("SELECT * FROM invoices WHERE id=?", (iid,)).fetchone()
            # ใบที่ 3 บันทึกวันนี้ แต่ลงวันที่ชำระเป็นเมื่อวาน
            paid = today if i < 2 else b.add_months(today[:7], -1) + "-15"
            record_payment(db, inv, inv["total"], paid, "เงินสด")
        db.commit()
    page = client.get(f"/admin/reports/daily?date={today}").get_data(as_text=True)
    assert "ใบเสร็จวันนี้ (2 ใบ" in page and "รวม 2 ใบ" in page
    assert "ลงวันที่ชำระเป็นวันอื่น (1 ใบ" in page and "ห้อง 26/3" in page


def test_app_uses_thai_time():
    import time
    import condo  # noqa: F401
    assert time.localtime().tm_gmtoff == 7 * 3600


def test_reset_and_cancel_keep_receipts_in_daily_report(app, client):
    """รีเซ็ตห้อง / ยกเลิกใบเสร็จ: ใบเสร็จไม่หายจากรายงานรายวัน และเลขที่ไม่ถูกใช้ซ้ำ"""
    from flask import g
    from condo import billing as b
    from condo.views_admin import record_payment
    s = Session(client)
    s.login("admin", "admin123")
    for n in range(1, 4):
        s.post("/admin/units/new", {"unit_no": f"26/{n}", "unit_type": "room", "active": "1"})
    today = __import__("datetime").date.today().isoformat()
    with app.test_request_context():
        db = get_db()
        g.user = db.execute("SELECT * FROM users").fetchone()
        ct = db.execute("SELECT * FROM charge_types WHERE name='ค่าส่วนกลาง'").fetchone()
        pays = []
        for unit in db.execute("SELECT * FROM units ORDER BY id").fetchall():
            iid, _ = b.create_invoice(db, unit, "2026-10", [b.charge_item(db, ct, unit, "2026-10", b.load_selections(db))],
                                      {}, today, today)
            inv = db.execute("SELECT * FROM invoices WHERE id=?", (iid,)).fetchone()
            pays.append(record_payment(db, inv, inv["total"], today, "เงินสด"))
        db.commit()
        uids = [r[0] for r in db.execute("SELECT id FROM units ORDER BY id")]
        pid2 = db.execute("SELECT id FROM payments WHERE receipt_no=?", (pays[1],)).fetchone()[0]
    s.post(f"/admin/units/{uids[2]}/reset", {})          # ห้อง 26/3 (ใบเสร็จใบที่ 3)
    s.post(f"/admin/payments/{pid2}/delete", {})         # ยกเลิกใบที่ 2
    page = client.get(f"/admin/reports/daily?date={today}").get_data(as_text=True)
    assert "ใบเสร็จวันนี้ (1 ใบ" in page
    assert "ใบเสร็จที่ยกเลิก / ถูกล้าง (2 ใบ" in page and pays[1] in page and pays[2] in page
    assert "ออกทั้งหมด 3 ใบ" in page
    with app.app_context():
        db = get_db()
        assert b.next_number(db, "payments", "receipt_no", today) == f"0004/{today[5:7]}/{today[:4]}"
        # ใบเสร็จที่ถูกลบไปก่อนมีที่เก็บ: กู้จากประวัติการใช้งาน และไม่ใช้เลขซ้ำ
        db.execute("DELETE FROM payments_cancelled WHERE receipt_no=?", (pays[2],))
        db.commit()
        assert b.next_number(db, "payments", "receipt_no", today) == f"0004/{today[5:7]}/{today[:4]}"
    page = client.get(f"/admin/reports/daily?date={today}").get_data(as_text=True)
    assert pays[2] in page and "ถูกลบไปแล้ว (จากประวัติการใช้งาน)" in page


def test_debt_plan_custom_schedule_and_penalties(app, client):
    """ประนอมหนี้: กำหนดยอด/เดือนแต่ละงวดเอง + เบี้ยปรับ และแก้ตารางผ่อนภายหลังได้"""
    s = Session(client)
    s.login("admin", "admin123")
    s.post("/admin/units/import", {"csv_text": "26/18,A,1,30,สมศรี,081\n"})
    with app.app_context():
        from condo import billing as b
        db = get_db()
        unit = db.execute("SELECT * FROM units").fetchone()
        item = {"charge_type_id": None, "description": "ค่าส่วนกลาง", "detail": "", "quantity": 1, "unit_label": "",
                "unit_price": 1000.0, "amount": 1000.0, "vat_amount": 0.0, "sort_order": 1, "kind": "manual"}
        inv_id, _ = b.create_invoice(db, unit, "2026-05", [item], {}, "2026-05-01", "2026-05-15")
        db.commit()
        pens = [x.strip() for x in __import__("condo.db", fromlist=["get_settings"]).get_settings()
                .get("penalty_types", "").splitlines() if x.strip()]
    assert pens
    page = client.get(f"/admin/debts/new?unit_id={unit['id']}").get_data(as_text=True)
    assert 'name="pen_0"' in page and "schedule-editor" in page
    # หนี้ 1000 + เบี้ยปรับ 200 = 1200: ตกลงงวดแรก 200 (ม.ค.), งวดสอง 400 (มี.ค. เว้น ก.พ.), งวดสาม 600
    base = {"unit_id": unit["id"], f"inv_{inv_id}": "1", "pen_0": "200", "installments": "3", "start_period": "2027-01"}
    r = s.post("/admin/debts/new", {**base, "sch_period": ["2027-01", "2027-03", "2027-04"],
                                    "sch_amount": ["200", "400", "500"]})
    assert r.status_code == 200 and "ไม่เท่ากับยอดหนี้" in r.get_data(as_text=True)
    r = s.post("/admin/debts/new", {**base, "sch_period": ["2027-01", "2027-03", "2027-04"],
                                    "sch_amount": ["200", "400", "600"]})
    plan_url = r.headers["Location"]
    with app.app_context():
        db = get_db()
        plan = db.execute("SELECT * FROM debt_plans").fetchone()
        assert plan["total"] == 1200 and plan["installments"] == 3 and plan["start_period"] == "2027-01"
        assert [tuple(x) for x in db.execute("SELECT period, amount FROM debt_plan_installments ORDER BY no")] == \
            [("2027-01", 200), ("2027-03", 400), ("2027-04", 600)]
        pen = db.execute("SELECT * FROM invoice_items WHERE kind='penalty'").fetchone()
        assert (pen["description"], pen["amount"]) == (pens[0], 200)
    page = client.get(plan_url).get_data(as_text=True)
    assert "ยอดแต่ละงวดตามตาราง" in page and "แก้ไขตารางผ่อน" in page
    assert "ตามจำนวนเงินและเดือนในตารางผ่อน" in client.get(f"/admin/debts/{plan['id']}/print").get_data(as_text=True)
    # จ่ายงวดแรกแล้ว ลูกบ้านไม่สะดวก: ขอผ่อนที่เหลือ 1000 เป็น 4 งวด งวดละ 250
    s.post(f"/admin/debts/{plan['id']}/pay", {"amount": "200", "paid_at": "2027-01-05", "method": "เงินสด"})
    new = {"sch_period": ["2027-01", "2027-02", "2027-03", "2027-04", "2027-05"],
           "sch_amount": ["200", "250", "250", "250", "250"]}
    s.post(f"/admin/debts/{plan['id']}/schedule", new)
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT installments FROM debt_plans").fetchone()[0] == 5
    # งวดที่จ่ายครบแล้วแก้ไม่ได้
    s.post(f"/admin/debts/{plan['id']}/schedule", {"sch_period": ["2027-02", "2027-03"], "sch_amount": ["600", "600"]})
    with app.app_context():
        assert get_db().execute("SELECT installments FROM debt_plans").fetchone()[0] == 5


def test_activity_log_owner_only_and_every_day_of_month(app, client):
    """ประวัติการใช้งาน: เฉพาะ admin หลักดูได้ / ดูรายเดือนได้ครบทุกวัน (ไม่ตัดที่ 500 รายการล่าสุด)"""
    s = Session(client)
    s.login("admin", "admin123")
    with app.app_context():
        db = get_db()
        # วันที่ 16 มีรายการ แล้วตามด้วยรายการอื่นอีกมาก (เดิมหน้าแสดงแค่ 500 รายการล่าสุด วันที่ 16 จึงหลุด)
        db.execute("INSERT INTO activity_log (username, action, created_at) VALUES ('admin','รับชำระ วันสิบหก','2026-11-16 10:00:00')")
        db.executemany("INSERT INTO activity_log (username, action, created_at) VALUES ('admin','งานอื่น',?)",
                       [(f"2026-11-{17 + i % 13:02d} 09:00:00",) for i in range(600)])
        db.commit()
    page = client.get("/admin/activity?month=2026-11").get_data(as_text=True)
    assert "รับชำระ วันสิบหก" in page and "601 รายการทั้งเดือน" in page
    page = client.get("/admin/activity?date=2026-11-16").get_data(as_text=True)
    assert "รับชำระ วันสิบหก" in page and "งานอื่น" not in page
    # ผู้ดูแลอีกคน (role admin แต่ไม่ใช่บัญชี admin หลัก) ดูไม่ได้ และไม่เห็นเมนู
    s.post("/admin/users/new", {"username": "staff1", "password": "secret1", "role": "admin", "active": "1"})
    s.post("/logout")
    s.login("staff1", "secret1")
    assert client.get("/admin/activity").status_code == 302
    assert "ประวัติการใช้งาน" not in client.get("/admin/").get_data(as_text=True)
