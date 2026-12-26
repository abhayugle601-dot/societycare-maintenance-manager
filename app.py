import os
import sqlite3
import hmac
import uuid
from datetime import datetime, date
from functools import wraps
from urllib.parse import urlencode
from io import BytesIO

from dotenv import load_dotenv
from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, send_file, send_from_directory, abort
)
from werkzeug.security import generate_password_hash, check_password_hash
import gspread
from google.oauth2.service_account import Credentials

app = Flask(__name__)
load_dotenv(os.path.join(app.root_path, ".env"), override=True)
SOCIETY_UPI_ID = os.getenv("SOCIETY_UPI_ID", "").strip()
SOCIETY_UPI_NAME = os.getenv("SOCIETY_UPI_NAME", "Society Maintenance")

app.secret_key = os.getenv("SECRET_KEY", "change-this-secret-key-before-deployment")
# Secure session cookies when deployed behind HTTPS. Local development remains unchanged.
IS_PRODUCTION = os.getenv("FLASK_ENV", "").strip().lower() == "production" or os.getenv("RENDER", "").strip().lower() == "true"
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
)
DB_PATH = os.getenv("DATABASE_PATH", "society.db")
SOCIETY_NAME = os.getenv("SOCIETY_NAME", "ABC Residency Co-operative Housing Society")
SOCIETY_ADDRESS = os.getenv("SOCIETY_ADDRESS", "Pune, Maharashtra")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "Admin@123")
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "")

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    con = db()

    # --------------------------------------------------
    # 1. Create database tables first
    # --------------------------------------------------
    con.executescript("""
        CREATE TABLE IF NOT EXISTS members(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            member_code TEXT UNIQUE,
            flat_no TEXT,
            name TEXT,
            phone TEXT,
            email TEXT,
            monthly_amount REAL DEFAULT 0,
            pin_hash TEXT,
            active INTEGER DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS bills(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_no TEXT UNIQUE,
            member_id INTEGER,
            month TEXT,
            amount REAL,
            penalty REAL DEFAULT 0,
            paid_amount REAL DEFAULT 0,
            late_fee_paid REAL DEFAULT 0,
            status TEXT DEFAULT 'Pending',
            created_at TEXT,
            FOREIGN KEY(member_id) REFERENCES members(id)
        );

        CREATE TABLE IF NOT EXISTS payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            txn_id TEXT UNIQUE,
            receipt_no TEXT UNIQUE,
            member_id INTEGER,
            bill_id INTEGER,
            amount REAL,
            mode TEXT,
            status TEXT,
            gateway_payment_id TEXT,
            paid_at TEXT,
            notes TEXT,
            FOREIGN KEY(member_id) REFERENCES members(id),
            FOREIGN KEY(bill_id) REFERENCES bills(id)
        );
    """)

    # --------------------------------------------------
    # 2. Check existing members table columns
    # --------------------------------------------------
    columns = [
        row["name"]
        for row in con.execute(
            "PRAGMA table_info(members)"
        ).fetchall()
    ]

    # --------------------------------------------------
    # 3. Add username column if missing
    # --------------------------------------------------
    if "username" not in columns:
        con.execute(
            "ALTER TABLE members ADD COLUMN username TEXT"
        )

    # --------------------------------------------------
    # 4. Assign Member ID as username to existing records
    # --------------------------------------------------
    con.execute("""
        UPDATE members
        SET username = member_code
        WHERE username IS NULL OR username = ''
    """)

    # --------------------------------------------------
    # 5. Create unique username index
    # --------------------------------------------------
    con.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_members_username
        ON members(username)
    """)

    # Safe, additive payment migrations. Existing payment and bill rows are retained.
    payment_columns = {row["name"] for row in con.execute("PRAGMA table_info(payments)").fetchall()}
    if "gateway_order_id" not in payment_columns:
        con.execute("ALTER TABLE payments ADD COLUMN gateway_order_id TEXT")
    if "sheet_synced" not in payment_columns:
        con.execute("ALTER TABLE payments ADD COLUMN sheet_synced INTEGER DEFAULT 0")
        # Treat pre-update historical receipts as already handled; do not bulk-append them again.
        con.execute("UPDATE payments SET sheet_synced=1 WHERE status='Paid'")

    con.execute("""
        CREATE TABLE IF NOT EXISTS payment_allocations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            payment_id INTEGER NOT NULL,
            bill_id INTEGER NOT NULL,
            allocated_amount REAL NOT NULL,
            late_fee_amount REAL DEFAULT 0,
            FOREIGN KEY (payment_id) REFERENCES payments(id),
            FOREIGN KEY (bill_id) REFERENCES bills(id),
            UNIQUE (payment_id, bill_id)
        )
    """)
    # Additive migrations for the one-time per-bill late fee. Existing balances
    # and historical payments are not rewritten.
    bill_columns = {r["name"] for r in con.execute("PRAGMA table_info(bills)").fetchall()}
    if "late_fee_paid" not in bill_columns:
        con.execute("ALTER TABLE bills ADD COLUMN late_fee_paid REAL DEFAULT 0")
    allocation_columns = {r["name"] for r in con.execute("PRAGMA table_info(payment_allocations)").fetchall()}
    if "late_fee_amount" not in allocation_columns:
        con.execute("ALTER TABLE payment_allocations ADD COLUMN late_fee_amount REAL DEFAULT 0")



    count = con.execute("SELECT COUNT(*) FROM members").fetchone()[0]
    if count == 0:
        con.execute("INSERT INTO members(member_code,flat_no,name,phone,email,monthly_amount,pin_hash) VALUES(?,?,?,?,?,?,?)",
                    ("MEM-1001","A-302","Demo Member","9876543210","member@example.com",3500,generate_password_hash("1234")))
        con.execute("INSERT INTO members(member_code,flat_no,name,phone,email,monthly_amount,pin_hash) VALUES(?,?,?,?,?,?,?)",
                    ("MEM-1002","A-101","Amit Demo","9876543211","amit@example.com",4200,generate_password_hash("1234")))
    # Do not auto-create demo bills in an existing society database.
    # Managers create real monthly bills from the dashboard.
    con.commit()
    con.close()

def member_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if "member_id" not in session:
            return redirect(url_for("member_login"))
        return f(*args, **kwargs)
    return wrapped

def manager_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get("manager"):
            return redirect(url_for("manager_login"))
        return f(*args, **kwargs)
    return wrapped





def sync_google_sheet(payment):
    """Sync a confirmed payment to Google Sheets."""
    try:
        import gspread
        from google.oauth2.service_account import Credentials

        spreadsheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
        creds_path = os.getenv(
            "GOOGLE_SERVICE_ACCOUNT_FILE",
            "service-account.json"
        ).strip()

        if not spreadsheet_id:
            return False, "GOOGLE_SHEET_ID is missing"

        # Resolve credentials path relative to this application folder
        if not os.path.isabs(creds_path):
            creds_path = os.path.join(app.root_path, creds_path)

        if not os.path.exists(creds_path):
            return False, f"Credential file not found: {creds_path}"

        scopes = [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive"
        ]

        credentials = Credentials.from_service_account_file(
            creds_path,
            scopes=scopes
        )

        client = gspread.authorize(credentials)
        spreadsheet = client.open_by_key(spreadsheet_id)
        sheet = spreadsheet.worksheet("Payments")

        # Append payment data
        row = [
            payment["txn_id"],
            payment["paid_at"],
            payment["member_code"],
            payment["flat_no"],
            payment["member_name"],
            payment["month"],
            payment["amount"],
            payment["mode"],
            payment["status"],
            payment["receipt_no"],
            payment.get("gateway_payment_id", "")
        ]

        sheet.append_row(row, value_input_option="USER_ENTERED")

        app.logger.info(
            "Google Sheets sync successful for transaction %s",
            payment["txn_id"]
        )

        return True, "Payment synced successfully"

    except Exception as ex:
        app.logger.exception(
            "Google Sheets sync failed for transaction %s",
            payment.get("txn_id", "UNKNOWN")
        )
        return False, str(ex)



 

def test_google_sheets_connection():
    """Verify Google credentials, spreadsheet access, and the Payments worksheet."""
    spreadsheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    creds_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service-account.json").strip()
    if not spreadsheet_id:
        return False, "GOOGLE_SHEET_ID is missing in .env"
    if not os.path.isabs(creds_path):
        creds_path = os.path.join(app.root_path, creds_path)
    if not os.path.isfile(creds_path):
        return False, "Google service-account JSON file was not found in the application folder"
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        scopes = ["https://www.googleapis.com/auth/spreadsheets",
                  "https://www.googleapis.com/auth/drive"]
        credentials = Credentials.from_service_account_file(creds_path, scopes=scopes)
        client = gspread.authorize(credentials)
        spreadsheet = client.open_by_key(spreadsheet_id)
        worksheet = spreadsheet.worksheet("Payments")
        return True, f"Spreadsheet: {spreadsheet.title}; worksheet: {worksheet.title}"
    except Exception as exc:
        app.logger.exception("Google Sheets connection test failed")
        return False, str(exc)


def get_member(member_id):
    con = db()
    m = con.execute("SELECT * FROM members WHERE id=? AND active=1", (member_id,)).fetchone()
    con.close()
    return m

def member_balance(member_id):
    con = db()
    rows = con.execute("SELECT amount,penalty,paid_amount FROM bills WHERE member_id=?", (member_id,)).fetchall()
    con.close()
    return sum((r["amount"]+r["penalty"]-r["paid_amount"]) for r in rows)

def generate_bill_number():
    return "BILL-" + datetime.now().strftime("%Y%m") + "-" + uuid.uuid4().hex[:6].upper()

def generate_receipt_number():
    return "REC-" + datetime.now().strftime("%Y%m%d") + "-" + uuid.uuid4().hex[:6].upper()


def _late_fee_for_bill(bill, payment_date=None):
    """Return the one-time ₹50 late fee for an outstanding bill, based on payment date.

    Older months are always chargeable. The current month is chargeable from
    the 10th onward. Future months and already-fee-paid bills are not charged.
    """
    payment_date = payment_date or date.today()
    month_text = str(bill["month"] or "")
    try:
        bill_month = datetime.strptime(month_text[:7], "%Y-%m").date().replace(day=1)
    except (TypeError, ValueError):
        return 0.0
    current_month = payment_date.replace(day=1)
    fee_already_paid = float(bill["late_fee_paid"] or 0) if "late_fee_paid" in bill.keys() else 0.0
    maintenance_due = max(0.0, float(bill["amount"] or 0) + float(bill["penalty"] or 0) - float(bill["paid_amount"] or 0))
    if maintenance_due <= 0 or fee_already_paid >= 50.0 or bill_month > current_month:
        return 0.0
    if bill_month < current_month or payment_date.day >= 10:
        return 50.0
    return 0.0

def _decorate_bill_for_payment(bill, payment_date=None):
    maintenance_due = round(max(0.0, float(bill["amount"] or 0) + float(bill["penalty"] or 0) - float(bill["paid_amount"] or 0)), 2)
    late_fee = round(_late_fee_for_bill(bill, payment_date), 2)
    return {"id": bill["id"], "month": bill["month"], "bill_no": bill["bill_no"],
            "amount": float(bill["amount"] or 0), "penalty": float(bill["penalty"] or 0),
            "paid_amount": float(bill["paid_amount"] or 0),
            "late_fee_paid": float(bill["late_fee_paid"] or 0),
            "maintenance_due": maintenance_due, "outstanding": maintenance_due,
            "late_fee": late_fee, "payable": round(maintenance_due + late_fee, 2)}

@app.route("/offline")
def offline_page():
    return send_from_directory(app.static_folder, "offline.html")

@app.route("/service-worker.js")
def service_worker():
    """Serve the PWA service worker from the site root so it can control all pages."""
    response = send_from_directory(app.static_folder, "service-worker.js", mimetype="application/javascript")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response

@app.route("/")
def home():
    return render_template("home.html", society=SOCIETY_NAME)

@app.route("/member/login", methods=["GET", "POST"])
def member_login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        con = db()
        m = con.execute(
            """
            SELECT * FROM members
            WHERE username=? AND active=1
            """,
            (username,)
        ).fetchone()
        con.close()

        if m and check_password_hash(m["pin_hash"], password):
            session.clear()
            session["member_id"] = m["id"]
            return redirect(url_for("member_dashboard"))

        flash("Invalid username or password.", "danger")

    return render_template("member_login.html")

@app.route("/member/logout")
def member_logout():
    session.pop("member_id", None)
    return redirect(url_for("member_login"))

@app.route("/member")
@member_required
def member_dashboard():
    m = get_member(session["member_id"])
    if not m:
        session.pop("member_id", None)
        return redirect(url_for("member_login"))
    con = db()
    try:
        bills = con.execute(
            "SELECT * FROM bills WHERE member_id=? ORDER BY month DESC, id DESC",
            (m["id"],)
        ).fetchall()
        payments = con.execute("""
            SELECT p.*,
                   COALESCE((SELECT group_concat(COALESCE(NULLIF(b.bill_no,''), b.month), ', ')
                             FROM payment_allocations pa JOIN bills b ON b.id=pa.bill_id
                             WHERE pa.payment_id=p.id),
                            (SELECT COALESCE(NULLIF(b.bill_no,''), b.month)
                             FROM bills b WHERE b.id=p.bill_id), 'Bill payment') AS bill_reference,
                   COALESCE((SELECT group_concat(b.month, ', ')
                             FROM payment_allocations pa JOIN bills b ON b.id=pa.bill_id
                             WHERE pa.payment_id=p.id),
                            (SELECT b.month FROM bills b WHERE b.id=p.bill_id), '-') AS payment_months
            FROM payments p
            WHERE p.member_id=?
            ORDER BY p.id DESC
        """, (m["id"],)).fetchall()
    finally:
        con.close()
    payment_bills = [_decorate_bill_for_payment(b) for b in bills]
    due = round(sum(b["payable"] for b in payment_bills), 2)
    return render_template("member_dashboard.html", member=m, bills=payment_bills,
                           payments=payments, due=due, society=SOCIETY_NAME)


def _selected_bills_for_member(member_id, raw_ids):
    try:
        bill_ids = list(dict.fromkeys(int(x) for x in raw_ids))
    except (TypeError, ValueError):
        raise ValueError("Invalid bill selection.")
    if not bill_ids:
        raise ValueError("Please select at least one outstanding bill.")
    marks = ",".join("?" for _ in bill_ids)
    con = db()
    try:
        rows = con.execute(
            f"SELECT * FROM bills WHERE member_id=? AND id IN ({marks}) ORDER BY month, id",
            [member_id] + bill_ids
        ).fetchall()
    finally:
        con.close()
    if len(rows) != len(bill_ids):
        raise ValueError("One or more selected bills are invalid.")
    result, total = [], 0.0
    for bill in rows:
        item = _decorate_bill_for_payment(bill)
        if item["maintenance_due"] <= 0:
            raise ValueError(f"Bill {item['month']} is already paid.")
        result.append(item)
        total += item["payable"]
    return result, round(total, 2)


def _create_pending_payment(member, selected_bills, total_amount, mode, gateway_order_id=None):
    """Create a pending payment with separate maintenance and late-fee allocations."""
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        verified = []
        total = 0.0
        for item in selected_bills:
            bill = con.execute("SELECT * FROM bills WHERE id=? AND member_id=?", (item["id"], member["id"])).fetchone()
            if not bill:
                raise ValueError("A selected bill is no longer available.")
            current = _decorate_bill_for_payment(bill)
            if current["maintenance_due"] <= 0:
                raise ValueError(f"Bill {bill['month']} is already paid.")
            verified.append((bill, current["maintenance_due"], current["late_fee"]))
            total += current["payable"]
        total = round(total, 2)
        if total != round(float(total_amount), 2):
            raise ValueError("Bill amounts or late fees changed. Please return to the dashboard and try again.")
        txn_id = "TXN-" + uuid.uuid4().hex[:14].upper()
        cur = con.execute("""
            INSERT INTO payments
            (txn_id, receipt_no, member_id, bill_id, amount, mode, status,
             gateway_payment_id, gateway_order_id, paid_at, notes, sheet_synced)
            VALUES (?, NULL, ?, NULL, ?, ?, 'Pending', NULL, ?, ?, ?, 0)
        """, (txn_id, member["id"], total, mode, gateway_order_id,
              datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "Awaiting verified payment"))
        payment_id = cur.lastrowid
        for bill, maintenance_amount, late_fee_amount in verified:
            con.execute("""INSERT INTO payment_allocations
                           (payment_id,bill_id,allocated_amount,late_fee_amount) VALUES(?,?,?,?)""",
                        (payment_id, bill["id"], maintenance_amount, late_fee_amount))
        con.commit()
        return payment_id, txn_id
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _load_payment_receipt(con, payment_id, member_id=None):
    sql = """SELECT p.*, m.member_code, m.flat_no, m.name, m.phone
             FROM payments p JOIN members m ON m.id=p.member_id WHERE p.id=?"""
    params = [payment_id]
    if member_id is not None:
        sql += " AND p.member_id=?"
        params.append(member_id)
    return con.execute(sql, params).fetchone()


def _payment_bills(con, payment):
    if payment["bill_id"]:
        return con.execute("""SELECT b.month,b.bill_no,p.amount AS allocated_amount,0 AS late_fee_amount,b.amount,b.status
                              FROM bills b JOIN payments p ON p.bill_id=b.id WHERE p.id=?""",
                           (payment["id"],)).fetchall()
    return con.execute("""SELECT b.month,b.bill_no,pa.allocated_amount,COALESCE(pa.late_fee_amount,0) AS late_fee_amount,b.amount,b.status
                          FROM payment_allocations pa JOIN bills b ON b.id=pa.bill_id
                          WHERE pa.payment_id=? ORDER BY b.month,b.id""",
                       (payment["id"],)).fetchall()


def _sync_confirmed_payment(payment_id):
    """Append one row only after Paid; retries are possible if Sheets was unavailable."""
    con = db()
    try:
        p = con.execute("""SELECT p.*,m.member_code,m.flat_no,m.name AS member_name
                            FROM payments p JOIN members m ON m.id=p.member_id
                            WHERE p.id=? AND p.status='Paid' AND COALESCE(p.sheet_synced,0)=0""",
                        (payment_id,)).fetchone()
        if not p:
            return
        bills = _payment_bills(con, p)
        months = ", ".join(str(b["month"]) for b in bills)
        payload = {"txn_id": p["txn_id"], "paid_at": p["paid_at"],
                   "member_code": p["member_code"], "flat_no": p["flat_no"],
                   "member_name": p["member_name"], "month": months,
                   "amount": p["amount"], "mode": ("Cash" if p["mode"] in ("DEMO", "CASH") else p["mode"]), "status": p["status"],
                   "receipt_no": p["receipt_no"],
                   "gateway_payment_id": p["gateway_payment_id"] or p["gateway_order_id"] or ""}
    finally:
        con.close()
    ok, message = sync_google_sheet(payload)
    if ok:
        con = db()
        try:
            con.execute("UPDATE payments SET sheet_synced=1 WHERE id=? AND status='Paid'", (payment_id,))
            con.commit()
        finally:
            con.close()
    else:
        app.logger.error("Google Sheets sync pending for payment %s: %s", payment_id, message)


def _confirm_payment_and_allocate(payment_id, gateway_payment_id=None, manager_utr=None):
    """Idempotently settle a pending payment and allocate its amount to bills."""
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        payment = con.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone()
        if not payment:
            raise ValueError("Payment request not found.")
        if payment["status"] == "Paid":
            con.commit()
            return payment_id
        if payment["status"] != "Pending":
            raise ValueError("This payment is not pending.")
        allocations = con.execute("""SELECT pa.bill_id,pa.allocated_amount,COALESCE(pa.late_fee_amount,0) AS late_fee_amount,b.*
                                     FROM payment_allocations pa JOIN bills b ON b.id=pa.bill_id
                                     WHERE pa.payment_id=? AND b.member_id=?""",
                                  (payment_id, payment["member_id"])).fetchall()
        if not allocations:
            raise ValueError("No bill allocation exists for this payment.")
        allocated_total = round(sum(float(a["allocated_amount"]) + float(a["late_fee_amount"] or 0) for a in allocations), 2)
        if allocated_total != round(float(payment["amount"]), 2):
            raise ValueError("Payment allocation total does not match the payment amount.")
        for a in allocations:
            due = round(float(a["amount"] or 0) + float(a["penalty"] or 0) - float(a["paid_amount"] or 0), 2)
            maintenance_allocation = round(float(a["allocated_amount"]), 2)
            fee_allocation = round(float(a["late_fee_amount"] or 0), 2)
            expected_fee = _late_fee_for_bill(a)
            if maintenance_allocation <= 0 or maintenance_allocation > due + 0.001:
                raise ValueError("A bill balance changed after this payment request. Manager review is required.")
            if fee_allocation < 0 or fee_allocation > expected_fee + 0.001:
                raise ValueError("Late fee changed after this payment request. Please create a new payment request.")
        for a in allocations:
            new_paid = round(float(a["paid_amount"] or 0) + float(a["allocated_amount"]), 2)
            new_fee_paid = round(float(a["late_fee_paid"] or 0) + float(a["late_fee_amount"] or 0), 2)
            bill_total = round(float(a["amount"] or 0) + float(a["penalty"] or 0), 2)
            status = "Paid" if new_paid >= bill_total - 0.001 else "Part Paid"
            con.execute("UPDATE bills SET paid_amount=?,late_fee_paid=?,status=? WHERE id=?",
                        (new_paid, new_fee_paid, status, a["bill_id"]))
        receipt_no = generate_receipt_number()
        ref = gateway_payment_id or manager_utr or payment["gateway_payment_id"]
        notes = payment["notes"] or ""
        if manager_utr:
            notes = (notes + " | Manager-verified UTR: " + manager_utr).strip(" |")
        elif payment["mode"] == "UPI QR":
            notes = (notes + " | Manager confirmed bank credit").strip(" |")
        con.execute("""UPDATE payments SET status='Paid',receipt_no=?,gateway_payment_id=?,
                       paid_at=?,notes=? WHERE id=? AND status='Pending'""",
                    (receipt_no, ref, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), notes, payment_id))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    _sync_confirmed_payment(payment_id)
    return payment_id


@app.route("/member/pay/<int:bill_id>", methods=["GET", "POST"])
@member_required
def pay_bill(bill_id):
    member = get_member(session["member_id"])
    con = db()
    bill = con.execute("SELECT * FROM bills WHERE id=? AND member_id=?", (bill_id, member["id"])).fetchone()
    con.close()
    if not bill:
        abort(404)
    bill_payment = _decorate_bill_for_payment(bill)
    due = bill_payment["payable"]
    if due <= 0:
        flash("This bill is already paid.", "info")
        return redirect(url_for("member_dashboard"))
    if request.method == "POST":
        return redirect(url_for("member_dashboard"))
    return render_template("pay_bill.html", member=member, bill=bill_payment, amount_due=due, society=SOCIETY_NAME)


@app.route("/member/pay-selected", methods=["POST"])
@member_required
def pay_selected_bills():
    member = get_member(session["member_id"])
    if not member:
        abort(403)
    try:
        selected_bills, total_amount = _selected_bills_for_member(member["id"], request.form.getlist("bill_ids"))
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("member_dashboard"))
    mode = request.form.get("payment_mode", "UPI_QR").upper()
    if mode in ("CASH", "DEMO"):
        payment_id = _record_cash_payment(member, selected_bills, total_amount)
        return redirect(url_for("receipt", payment_id=payment_id))
    if mode == "RAZORPAY":
        if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
            flash("Razorpay is not configured. Please contact the manager.", "warning")
            return redirect(url_for("member_dashboard"))
        try:
            import razorpay
            client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))
            order = client.order.create({"amount": int(round(total_amount * 100)), "currency": "INR",
                                         "receipt": "SM-" + uuid.uuid4().hex[:12]})
            payment_id, txn_id = _create_pending_payment(member, selected_bills, total_amount,
                                                         "Razorpay", order["id"])
            con = db()
            try:
                con.execute("UPDATE payments SET notes=? WHERE id=?",
                            ("Razorpay order created: " + order["id"], payment_id))
                con.commit()
            finally:
                con.close()
            return render_template("combined_razorpay_checkout.html", member=member,
                                   payment_id=payment_id, txn_id=txn_id, order_id=order["id"],
                                   amount_paise=int(round(total_amount * 100)),
                                   amount=total_amount, key_id=RAZORPAY_KEY_ID,
                                   society=SOCIETY_NAME, description=", ".join(x["month"] for x in selected_bills),
                                   selected_bills=selected_bills)
        except Exception:
            app.logger.exception("Razorpay combined order creation failed")
            flash("Unable to start Razorpay payment. No bill was marked paid.", "danger")
            return redirect(url_for("member_dashboard"))
    if mode == "UPI_QR":
        if not SOCIETY_UPI_ID:
            flash("Society UPI ID is not configured. Please contact the manager.", "danger")
            return redirect(url_for("member_dashboard"))
        try:
            payment_id, txn_id = _create_pending_payment(member, selected_bills, total_amount, "UPI QR")
            upi_url = "upi://pay?" + urlencode({"pa": SOCIETY_UPI_ID, "pn": SOCIETY_UPI_NAME,
                                                "am": f"{total_amount:.2f}", "cu": "INR",
                                                "tn": f"{txn_id} Flat {member['flat_no']}"})
            import qrcode
            qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M,
                               box_size=10, border=4)
            qr.add_data(upi_url)
            qr.make(fit=True)
            folder = os.path.join(app.root_path, "static", "generated_qr")
            os.makedirs(folder, exist_ok=True)
            filename = f"upi_{payment_id}_{uuid.uuid4().hex[:8]}.png"
            qr.make_image(fill_color="black", back_color="white").save(os.path.join(folder, filename))
            return render_template("pay_selected.html", member=member, selected_bills=selected_bills,
                                   total_amount=total_amount, selected_months=", ".join(x["month"] for x in selected_bills),
                                   society=SOCIETY_NAME, society_qr_image="generated_qr/" + filename,
                                   society_upi_id=SOCIETY_UPI_ID, payment_id=payment_id, txn_id=txn_id)
        except Exception:
            app.logger.exception("UPI QR payment intent creation failed")
            flash("Unable to create UPI payment request. No bill was marked paid.", "danger")
            return redirect(url_for("member_dashboard"))
    flash("Invalid payment option.", "danger")
    return redirect(url_for("member_dashboard"))


@app.route("/payment/verify-combined", methods=["POST"])
@member_required
def verify_combined_payment():
    try:
        import razorpay
        payment_id = int(request.form.get("payment_record_id", "0"))
        rp_payment_id = request.form.get("razorpay_payment_id", "").strip()
        order_id = request.form.get("razorpay_order_id", "").strip()
        signature = request.form.get("razorpay_signature", "").strip()
        con = db()
        try:
            record = con.execute("SELECT * FROM payments WHERE id=? AND member_id=?",
                                 (payment_id, session["member_id"])).fetchone()
        finally:
            con.close()
        if not record or record["mode"] != "Razorpay" or record["status"] != "Pending":
            raise ValueError("Pending Razorpay payment not found.")
        if not record["gateway_order_id"] or order_id != record["gateway_order_id"]:
            raise ValueError("Razorpay order does not match this payment request.")
        client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))
        client.utility.verify_payment_signature({"razorpay_payment_id": rp_payment_id,
                                                  "razorpay_order_id": order_id,
                                                  "razorpay_signature": signature})
        rp_payment = client.payment.fetch(rp_payment_id)
        if rp_payment.get("order_id") != order_id or rp_payment.get("currency") != "INR":
            raise ValueError("Razorpay payment details do not match the order.")
        if int(rp_payment.get("amount", 0)) != int(round(float(record["amount"]) * 100)):
            raise ValueError("Razorpay amount does not match the requested amount.")
        if rp_payment.get("status") == "authorized":
            # Capture only the exact amount associated with this stored payment intent.
            client.payment.capture(rp_payment_id, int(round(float(record["amount"]) * 100)))
            rp_payment = client.payment.fetch(rp_payment_id)
        if rp_payment.get("status") != "captured":
            raise ValueError("Payment has not been captured by Razorpay yet.")
        _confirm_payment_and_allocate(payment_id, gateway_payment_id=rp_payment_id)
        return redirect(url_for("receipt", payment_id=payment_id))
    except Exception as exc:
        app.logger.exception("Combined Razorpay verification failed")
        flash("Payment is not confirmed: " + str(exc), "danger")
        return redirect(url_for("member_dashboard"))


def _record_cash_payment(member, selected_bills, total_amount):
    payment_id, txn_id = _create_pending_payment(member, selected_bills, total_amount, "CASH")
    _confirm_payment_and_allocate(payment_id, gateway_payment_id="CASH-" + uuid.uuid4().hex[:12].upper())
    con = db()
    try:
        con.execute("UPDATE payments SET mode='CASH', notes='CASH PAYMENT' WHERE id=?", (payment_id,))
        con.commit()
    finally:
        con.close()
    return payment_id


@app.route("/receipt/<int:payment_id>")
@member_required
def receipt(payment_id):
    con = db()
    try:
        p = _load_payment_receipt(con, payment_id, session["member_id"])
        if not p or p["status"] != "Paid":
            abort(404)
        bills = _payment_bills(con, p)
        return render_template("receipt.html", p=p, bills=bills,
                               society=SOCIETY_NAME, address=SOCIETY_ADDRESS)
    finally:
        con.close()


@app.route("/receipt/<int:payment_id>/pdf")
@member_required
def receipt_pdf(payment_id):
    con = db()
    try:
        p = _load_payment_receipt(con, payment_id, session["member_id"])
        if not p or p["status"] != "Paid":
            abort(404)
        bills = _payment_bills(con, p)
    finally:
        con.close()
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from reportlab.lib.units import mm
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4
    c.setTitle("Maintenance Payment Receipt")
    c.setFont("Helvetica-Bold", 17)
    c.drawCentredString(width/2, height-30*mm, SOCIETY_NAME[:90])
    c.setFont("Helvetica", 9)
    c.drawCentredString(width/2, height-38*mm, SOCIETY_ADDRESS[:110])
    c.setFont("Helvetica-Bold", 14)
    c.drawCentredString(width/2, height-52*mm, "MAINTENANCE PAYMENT RECEIPT")
    c.line(20*mm, height-57*mm, width-20*mm, height-57*mm)
    details = [("Receipt No.", p["receipt_no"] or "-"), ("Transaction ID", p["txn_id"] or "-"),
               ("Member ID", p["member_code"]), ("Member Name", p["name"]),
               ("Flat No.", p["flat_no"]), ("Payment Date", p["paid_at"] or "-"),
               ("Payment Mode", "Cash" if p["mode"] in ("DEMO", "CASH") else p["mode"]), ("Gateway / UTR Ref.", p["gateway_payment_id"] or "-"),
               ("Bank Verification", "Confirmed by society manager" if p["mode"] == "UPI QR" else "-"),
               ("Amount Paid", f"INR {float(p['amount']):,.2f}")]
    y = height-70*mm
    c.setFont("Helvetica", 10)
    for label, value in details:
        c.drawString(25*mm, y, str(label))
        c.drawString(80*mm, y, str(value)[:75])
        y -= 9*mm
    y -= 3*mm
    c.setFont("Helvetica-Bold", 10)
    c.drawString(25*mm, y, "Bill allocation")
    y -= 8*mm
    c.setFont("Helvetica", 9)
    for b in bills:
        line = (f"{b['month']} | {b['bill_no'] or 'Bill reference unavailable'} | "
                f"Maintenance INR {float(b['allocated_amount']):,.2f} | "
                f"Late fee INR {float(b['late_fee_amount'] or 0):,.2f} | "
                f"Total INR {float(b['allocated_amount']) + float(b['late_fee_amount'] or 0):,.2f}")
        c.drawString(25*mm, y, line[:105])
        y -= 7*mm
        if y < 25*mm:
            c.showPage(); y = height-25*mm; c.setFont("Helvetica", 9)
    c.setFont("Helvetica", 8)
    c.drawCentredString(width/2, 15*mm, "Computer-generated receipt. No signature required.")
    c.save(); buf.seek(0)
    return send_file(buf, mimetype="application/pdf", as_attachment=True,
                     download_name=f"{p['receipt_no'] or p['txn_id']}.pdf")


@app.route("/manager/login", methods=["GET", "POST"])
def manager_login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        valid_username = hmac.compare_digest(username, ADMIN_USERNAME)
        valid_password = hmac.compare_digest(password, ADMIN_PASSWORD)

        if valid_username and valid_password:
            session.clear()
            session["manager"] = True
            session["manager_username"] = username

            flash("Manager login successful.", "success")
            return redirect(url_for("manager_dashboard"))

        flash("Invalid username or password.", "danger")

    return render_template("manager_login.html")


@app.route("/manager/logout")
def manager_logout():
    session.clear()
    flash("You have been logged out successfully.", "info")
    return redirect(url_for("home"))


@app.route("/manager")
@manager_required
def manager_dashboard():
    con = db()
    try:
        members = con.execute("SELECT * FROM members ORDER BY flat_no").fetchall()
        bills = con.execute("SELECT b.*,m.flat_no,m.name,m.member_code FROM bills b JOIN members m ON b.member_id=m.id ORDER BY b.month DESC").fetchall()
        payments = con.execute("""SELECT p.*,m.flat_no,m.name,m.member_code,
            COALESCE((SELECT group_concat(b.month, ', ') FROM payment_allocations pa JOIN bills b ON b.id=pa.bill_id WHERE pa.payment_id=p.id),
                     (SELECT b.month FROM bills b WHERE b.id=p.bill_id), '-') AS month
            FROM payments p JOIN members m ON p.member_id=m.id
            ORDER BY p.id DESC LIMIT 100""").fetchall()
        pending_payments = con.execute("""SELECT p.*,m.flat_no,m.name,m.member_code,
            (SELECT group_concat(b.month, ', ') FROM payment_allocations pa JOIN bills b ON b.id=pa.bill_id WHERE pa.payment_id=p.id) AS months
            FROM payments p JOIN members m ON p.member_id=m.id
            WHERE p.status='Pending' AND p.mode='UPI QR' ORDER BY p.id DESC""").fetchall()
        total_collection = con.execute("SELECT COALESCE(SUM(amount),0) FROM payments WHERE status='Paid'").fetchone()[0]
        today = datetime.now().strftime("%Y-%m-%d")
        today_collection = con.execute("SELECT COALESCE(SUM(amount),0) FROM payments WHERE status='Paid' AND paid_at LIKE ?", (today+"%",)).fetchone()[0]
        outstanding_rows = con.execute("SELECT * FROM bills").fetchall()
        outstanding = round(sum(_decorate_bill_for_payment(b)["payable"] for b in outstanding_rows), 2)
    finally:
        con.close()
    return render_template("manager_dashboard.html", members=members, bills=bills,
        payments=payments, pending_payments=pending_payments,
        total_collection=total_collection, today_collection=today_collection,
        outstanding=outstanding, society=SOCIETY_NAME)


@app.route("/manager/payments/retry-sheets", methods=["POST"])
@manager_required
def manager_retry_google_sheets_sync():
    con = db()
    try:
        pending_ids = [r["id"] for r in con.execute(
            "SELECT id FROM payments WHERE status='Paid' AND COALESCE(sheet_synced,0)=0 ORDER BY id"
        ).fetchall()]
    finally:
        con.close()
    for payment_id in pending_ids:
        _sync_confirmed_payment(payment_id)
    flash(f"Google Sheets retry completed for {len(pending_ids)} payment(s). Check the application log for any remaining failures.", "info")
    return redirect(url_for("manager_dashboard"))


@app.route("/manager/payments/<int:payment_id>/confirm", methods=["POST"])
@manager_required
def manager_confirm_upi_payment(payment_id):
    # One-click manager approval: the manager checks the society bank credit
    # outside the app, then confirms this matching pending payment here.
    # UTR entry is optional so it does not add a second required action.
    utr = request.form.get("utr", "").strip() or None
    con = db()
    try:
        p = con.execute("SELECT * FROM payments WHERE id=? AND mode='UPI QR' AND status='Pending'", (payment_id,)).fetchone()
        if not p:
            flash("Pending UPI payment not found. It may already be processed.", "warning")
            return redirect(url_for("manager_dashboard"))
    finally:
        con.close()
    try:
        _confirm_payment_and_allocate(payment_id, manager_utr=utr)
        flash("UPI payment confirmed and bills updated. Receipt is now available in member history.", "success")
    except Exception as exc:
        app.logger.exception("Manager UPI confirmation failed")
        flash("Could not confirm payment: " + str(exc), "danger")
    return redirect(url_for("manager_dashboard"))


@app.route("/manager/members", methods=["GET", "POST"])
@manager_required
def manage_members():
    if request.method == "POST":    
        con = db()

        code = request.form.get("member_code", "").strip()
        flat = request.form.get("flat_no", "").strip()
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip()
        monthly = float(request.form.get("monthly_amount", 0))
        pin = request.form.get("pin", "").strip() or "1234"
        username = request.form.get("username", "").strip() or code

        try:
            con.execute("""
                INSERT INTO members
                (member_code, flat_no, name, phone, email,
                 monthly_amount, pin_hash, username)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                code, flat, name, phone, email, monthly,
                generate_password_hash(pin), username
            ))
            con.commit()
            flash("Member added successfully.", "success")

        except sqlite3.IntegrityError:
            flash("Member ID or username already exists.", "danger")

        con.close()
        return redirect(url_for("manage_members"))

    con = db()
    members = con.execute(
        "SELECT * FROM members ORDER BY flat_no"
    ).fetchall()
    con.close()

    return render_template(
        "members.html",
        members=members,
        society=SOCIETY_NAME
    )


@app.route("/manager/members/edit/<int:member_id>", methods=["GET", "POST"])
@manager_required
def edit_member(member_id):
    con = db()

    member = con.execute(
        "SELECT * FROM members WHERE id = ?", (member_id,)
    ).fetchone()

    if not member:
        con.close()
        flash("Member not found.", "danger")
        return redirect(url_for("manage_members"))

    if request.method == "POST":
        code = request.form.get("member_code", "").strip()
        flat = request.form.get("flat_no", "").strip()
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip()
        username = request.form.get("username", "").strip() or code
        new_pin = request.form.get("pin", "").strip()

        try:
            monthly = float(request.form.get("monthly_amount", 0))

            if new_pin:
                con.execute("""
                    UPDATE members
                    SET member_code=?, flat_no=?, name=?, phone=?,
                        email=?, monthly_amount=?, username=?, pin_hash=?
                    WHERE id=?
                """, (
                    code, flat, name, phone, email, monthly,
                    username, generate_password_hash(new_pin), member_id
                ))
            else:
                con.execute("""
                    UPDATE members
                    SET member_code=?, flat_no=?, name=?, phone=?,
                        email=?, monthly_amount=?, username=?
                    WHERE id=?
                """, (
                    code, flat, name, phone, email, monthly,
                    username, member_id
                ))

            con.commit()
            con.close()
            flash("Member updated successfully.", "success")
            return redirect(url_for("manage_members"))

        except sqlite3.IntegrityError:
            flash("Member ID or username already exists.", "danger")

        except ValueError:
            flash("Invalid monthly amount.", "danger")

    con.close()

    return render_template(
        "edit_member.html",
        member=member,
        society=SOCIETY_NAME
    )


@app.route("/manager/members/delete/<int:member_id>", methods=["POST"])
@manager_required
def delete_member(member_id):
    con = db()

    member = con.execute(
        "SELECT * FROM members WHERE id = ?", (member_id,)
    ).fetchone()

    if not member:
        con.close()
        flash("Member not found.", "danger")
        return redirect(url_for("manage_members"))

    bills = con.execute(
        "SELECT COUNT(*) FROM bills WHERE member_id = ?", (member_id,)
    ).fetchone()[0]

    payments = con.execute(
        "SELECT COUNT(*) FROM payments WHERE member_id = ?", (member_id,)
    ).fetchone()[0]

    if bills > 0 or payments > 0:
        con.execute(
            "UPDATE members SET active = 0 WHERE id = ?", (member_id,)
        )
        flash(
            "Member has financial records. Account deactivated instead.",
            "warning"
        )
    else:
        con.execute(
            "DELETE FROM members WHERE id = ?", (member_id,)
        )
        flash("Member deleted successfully.", "success")

    con.commit()
    con.close()

    return redirect(url_for("manage_members"))





@app.route("/member/combined-demo-receipt/<int:payment_id>")
@member_required
def combined_demo_receipt(payment_id):
    return redirect(url_for("receipt", payment_id=payment_id))


def ensure_payment_allocations_table():
    con = db()

    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS payment_allocations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payment_id INTEGER NOT NULL,
                bill_id INTEGER NOT NULL,
                allocated_amount REAL NOT NULL,
                FOREIGN KEY (payment_id) REFERENCES payments(id),
                FOREIGN KEY (bill_id) REFERENCES bills(id),
                UNIQUE (payment_id, bill_id)
            )
        """)

        con.commit()

        result = con.execute("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
            AND name = 'payment_allocations'
        """).fetchone()

        print("PAYMENT ALLOCATIONS TABLE:", result)

    finally:
        con.close()

@app.route("/manager/sheets")
@manager_required
def manager_sheets_setup():
    return render_template("sheets_help.html", society=SOCIETY_NAME)


@app.route("/manager/test-google-sheets", methods=["POST"])
@manager_required
def manager_test_google_sheets():

    try:
        success, message = test_google_sheets_connection()

        if success:
            flash("Google Sheets Connected Successfully! " + str(message), "success")
        else:
            flash("Google Sheets Connection Failed: " + str(message), "danger")

    except Exception:
        app.logger.exception("Google Sheets test failed")
        flash("Google Sheets test failed. Check server log.", "danger")

    return redirect(url_for("manager_dashboard"))    

@app.route("/manager/outstanding")
@manager_required
def outstanding_report():

    con = db()

    try:
        bills = con.execute("""
            SELECT
                b.*,
                m.member_code,
                m.flat_no,
                m.name AS member_name
            FROM bills b
            JOIN members m ON m.id = b.member_id
            WHERE (b.amount + b.penalty - b.paid_amount) > 0
            ORDER BY m.flat_no
        """).fetchall()

        bills = [dict(b) | _decorate_bill_for_payment(b) for b in bills]
        bills = [b for b in bills if b["payable"] > 0]
        return render_template(
            "outstanding_report.html",
            bills=bills, total_outstanding=round(sum(b["payable"] for b in bills), 2)
        )

    finally:
        con.close()

@app.route("/manager/bills")
@manager_required
def manager_bills():

    con = db()

    try:
        bills = con.execute("""
            SELECT
                b.*,
                m.member_code,
                m.flat_no,
                m.name AS member_name
            FROM bills b
            JOIN members m ON m.id = b.member_id
            ORDER BY b.id DESC
        """).fetchall()

        bills = [dict(b) | _decorate_bill_for_payment(b) for b in bills]
        return render_template(
            "manager_bills.html",
            bills=bills
        )

    finally:
        con.close()



@app.route("/manager/generate-bills", methods=["POST"])
@manager_required
def generate_bills():

    con = db()

    try:
        selected_month = request.form.get("month", "").strip()

        if not selected_month:
            flash("Please select a billing month.", "danger")
            return redirect(url_for("manager_dashboard"))

        members = con.execute("""
            SELECT id, member_code, name, monthly_amount
            FROM members
        """).fetchall()

        if not members:
            flash("No members found. Please add members first.", "warning")
            return redirect(url_for("manager_dashboard"))

        generated_count = 0
        skipped_count = 0

        for member in members:

            monthly_amount = float(member["monthly_amount"] or 0)

            if monthly_amount <= 0:
                skipped_count += 1
                continue

            # Prevent duplicate bills for the same member and month
            existing_bill = con.execute("""
                SELECT id
                FROM bills
                WHERE member_id = ? AND month = ?
            """, (member["id"], selected_month)).fetchone()

            if existing_bill:
                skipped_count += 1
                continue

            # Insert the new bill
            cursor = con.execute("""
                INSERT INTO bills (
                    member_id,
                    month,
                    amount,
                    penalty,
                    paid_amount,
                    status
                )
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                member["id"],
                selected_month,
                monthly_amount,
                0,
                0,
                "Unpaid"
            ))

            # Generate a unique bill number using the new bill ID
            bill_id = cursor.lastrowid
            month_code = selected_month.replace("-", "")
            bill_no = f"BILL-{month_code}-{bill_id:06d}"

            con.execute("""
                UPDATE bills
                SET bill_no = ?
                WHERE id = ?
            """, (bill_no, bill_id))

            generated_count += 1

        con.commit()

        flash(
            f"{generated_count} bills generated successfully. "
            f"{skipped_count} members skipped.",
            "success"
        )

    except Exception:
        con.rollback()
        app.logger.exception("Monthly bill generation failed")
        flash("Bill generation failed. Check server log.", "danger")

    finally:
        con.close()

    return redirect(url_for("manager_dashboard"))


    
# =========================================================
# START APPLICATION
# =========================================================

# Initialize database for both Gunicorn hosting and local execution
init_db()
ensure_payment_allocations_table()
con = db()

print("DATABASE PATH:", os.path.abspath(DB_PATH))

tables = con.execute("""
    SELECT name FROM sqlite_master
    WHERE type='table'
    ORDER BY name
""").fetchall()

print("DATABASE TABLES:", [row["name"] for row in tables])

con.close()
# Verify database initialization
con = db()

tables = con.execute("""
    SELECT name
    FROM sqlite_master
    WHERE type='table'
    ORDER BY name
""").fetchall()

app.logger.info("DATABASE PATH: %s", os.path.abspath(DB_PATH))
app.logger.info("DATABASE TABLES: %s", [row["name"] for row in tables])

con.close()
if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG", "0").strip() == "1")







