import os
import sqlite3
import hashlib
import hmac
import html
import base64
import json
import time
import io
import csv
import random
import smtplib
import ssl
import threading
import urllib.request
import urllib.parse
import urllib.error
from email.message import EmailMessage
from datetime import datetime, timezone, timedelta

IST_TZ = timezone(timedelta(hours=5, minutes=30))

def now_ist() -> datetime:
    return datetime.now(IST_TZ).replace(tzinfo=None)
from flask import Flask, request, jsonify, send_from_directory, Response, redirect, send_file
import xlsxwriter

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "sonicattend.db")
EXCEL_PATH = os.path.join(BASE_DIR, "SonicAttend_Attendance_Master.xlsx")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
USE_POSTGRES = bool(DATABASE_URL)

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from psycopg2.pool import ThreadedConnectionPool
except ImportError:
    psycopg2 = None
    RealDictCursor = None
    ThreadedConnectionPool = None

_PG_POOL = None
_PG_POOL_LOCK = threading.Lock()

TEST_MODE = os.environ.get("SONIC_TEST_MODE", "0") == "1"
ALLOW_DB_VIEW = os.environ.get("SONIC_ALLOW_DB_VIEW", "0") == "1"
SONIC_ADMIN_KEY = os.environ.get("SONIC_ADMIN_KEY", "").strip()
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
import secrets

def _load_or_create_auth_secret() -> str:
    env_sec = os.environ.get("SONIC_AUTH_SECRET", "").strip()
    if env_sec:
        return env_sec
    sec_path = os.path.join(BASE_DIR, ".sonic_secret")
    try:
        if os.path.exists(sec_path):
            with open(sec_path, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
                if len(val) >= 32:
                    return val
        val = secrets.token_hex(32)
        with open(sec_path, "w", encoding="utf-8") as fh:
            fh.write(val)
        return val
    except Exception:
        return secrets.token_hex(32)

AUTH_SECRET = _load_or_create_auth_secret()
AUTH_COOKIE_NAME = "sonic_auth"
DEVICE_COOKIE_NAME = "sonic_dev"

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587").strip() or "587")
SMTP_EMAIL = os.environ.get("SMTP_EMAIL", "").strip()
SMTP_PASSWORD = (os.environ.get("SMTP_APP_PASSWORD") or os.environ.get("SMTP_PASSWORD") or "").strip()
SMTP_FROM_NAME = os.environ.get("SMTP_FROM_NAME", "SonicAttend").strip()
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
RESEND_FROM = os.environ.get("RESEND_FROM", "").strip() or (
    f"{SMTP_FROM_NAME} <{SMTP_EMAIL}>" if SMTP_EMAIL else "SonicAttend <onboarding@resend.dev>"
)

PUBLIC_FILES = {"logo.png", "app_logo.png", "favicon.png", "sonic_codec.js", "device_bind.js", "theme.js", "favicon.ico"}

from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__, static_folder=None)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

def is_email_delivery_configured() -> bool:
    return bool(RESEND_API_KEY or (SMTP_EMAIL and SMTP_PASSWORD))

def _send_email_sync(to_email: str, subject: str, text_body: str, html_body: str) -> bool:
    try:
        if RESEND_API_KEY:
            payload = json.dumps({
                "from": RESEND_FROM,
                "to": [to_email],
                "subject": subject,
                "text": text_body,
                "html": html_body
            }).encode("utf-8")
            req = urllib.request.Request(
                "https://api.resend.com/emails",
                data=payload,
                headers={
                    "Authorization": f"Bearer {RESEND_API_KEY}",
                    "Content-Type": "application/json"
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                print(f"[MAIL RESEND] Sent registration email to {to_email} (HTTP {resp.status})")
            return True

        if SMTP_EMAIL and SMTP_PASSWORD:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = f"{SMTP_FROM_NAME} <{SMTP_EMAIL}>"
            msg["To"] = to_email
            msg.set_content(text_body)
            msg.add_alternative(html_body, subtype="html")

            ctx = ssl.create_default_context()
            if SMTP_PORT == 465:
                with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=12, context=ctx) as server:
                    server.login(SMTP_EMAIL, SMTP_PASSWORD)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=12) as server:
                    server.ehlo()
                    server.starttls(context=ctx)
                    server.ehlo()
                    server.login(SMTP_EMAIL, SMTP_PASSWORD)
                    server.send_message(msg)
            print(f"[MAIL SMTP] Sent registration email to {to_email}")
            return True
    except Exception as exc:
        print(f"[MAIL ERROR] Failed sending registration email to {to_email}: {exc}")
    return False

def send_registration_email_async(role: str, recipient_email: str, details: dict) -> dict:
    email_addr = normalize_email(recipient_email)
    if not email_addr:
        return {"queued": False, "status": "no_email"}
    if not is_email_delivery_configured():
        print(f"[MAIL SKIPPED] Set SMTP_EMAIL + SMTP_APP_PASSWORD (or RESEND_API_KEY) to send mail to {email_addr}")
        return {"queued": False, "status": "not_configured"}

    now_str = datetime.now().strftime("%d %b %Y, %I:%M %p")
    name = str(details.get("name", "User")).strip()
    role_title = "Faculty Account" if role == "faculty" else "Student Account"
    id_label = "Faculty ID" if role == "faculty" else "University USN"
    id_val = str(details.get("faculty_id" if role == "faculty" else "usn", "")).strip()
    meta_label = "Subject / Dept" if role == "faculty" else "Class / Branch"
    meta_val = (
        f"{details.get('subject', '')} • {details.get('department', '')}"
        if role == "faculty"
        else f"{details.get('semester', '')} • {details.get('branch', '')}"
    ).strip(" •")

    subject = f"SonicAttend Registration Confirmed ({id_val})"
    text_body = (
        f"Hello {name},\n\n"
        f"Your {role_title} has been successfully registered on SonicAttend.\n\n"
        f"{id_label}: {id_val}\n"
        f"Bound Email: {email_addr}\n"
        f"{meta_label}: {meta_val}\n"
        f"Registered At: {now_str}\n\n"
        f"You can now sign in with this email address to access SonicAttend.\n"
        f"— SonicAttend • VSMSRKITE Nipani\n"
    )
    html_body = f"""
    <div style="font-family:Arial,sans-serif;max-width:540px;margin:0 auto;padding:24px;background:#0b1326;color:#dae2fd;border-radius:14px;border:1px solid #2d3449;">
      <h2 style="margin:0 0 8px;color:#4edea3;">SonicAttend Registration Confirmed</h2>
      <p style="margin:0 0 16px;font-size:14px;color:#c8c5d0;">
        Hello <strong>{html.escape(name)}</strong>, your {html.escape(role_title)} is now active and bound to this email address.
      </p>
      <table style="width:100%;border-collapse:collapse;background:#131b2e;border-radius:10px;overflow:hidden;font-size:13px;">
        <tr><td style="padding:10px 14px;color:#928f9a;border-bottom:1px solid #222a3d;">{html.escape(id_label)}</td><td style="padding:10px 14px;font-weight:bold;color:#dae2fd;border-bottom:1px solid #222a3d;">{html.escape(id_val)}</td></tr>
        <tr><td style="padding:10px 14px;color:#928f9a;border-bottom:1px solid #222a3d;">Bound Email</td><td style="padding:10px 14px;color:#4cd7f6;border-bottom:1px solid #222a3d;">{html.escape(email_addr)}</td></tr>
        <tr><td style="padding:10px 14px;color:#928f9a;border-bottom:1px solid #222a3d;">{html.escape(meta_label)}</td><td style="padding:10px 14px;color:#dae2fd;border-bottom:1px solid #222a3d;">{html.escape(meta_val)}</td></tr>
        <tr><td style="padding:10px 14px;color:#928f9a;">Registered At</td><td style="padding:10px 14px;color:#dae2fd;">{html.escape(now_str)}</td></tr>
      </table>
      <p style="margin:18px 0 0;font-size:12px;color:#928f9a;">
        If you did not create this account, please notify your department coordinator immediately.<br/>
        VSMSRKITE Nipani • Dept of Computer Science &amp; Engineering
      </p>
    </div>
    """

    threading.Thread(
        target=_send_email_sync,
        args=(email_addr, subject, text_body, html_body),
        daemon=True
    ).start()
    return {"queued": True, "status": "queued"}

def normalize_email(email: str) -> str:
    return (email or "").strip().lower()

def is_valid_email(email: str) -> bool:
    email = normalize_email(email)
    if not email or "@" not in email or " " in email:
        return False
    local, _, domain = email.partition("@")
    return bool(local and "." in domain and not domain.startswith(".") and not domain.endswith("."))

def ensure_column(cursor, table: str, column: str, definition: str):
    if USE_POSTGRES:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = ?",
            (table,)
        )
        cols = {row["column_name"] for row in cursor.fetchall()}
    else:
        cursor.execute(f"PRAGMA table_info({table})")
        cols = {row[1] for row in cursor.fetchall()}
    if column not in cols:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

def _b64u_decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode(text + pad)

def make_auth_cookie(role: str, user_id: str, email: str = "") -> str:
    payload = json.dumps({
        "role": role,
        "id": user_id,
        "email": normalize_email(email),
        "exp": int(time.time()) + (86400 * 7)
    }, separators=(",", ":")).encode("utf-8")
    b64 = _b64u_encode(payload)
    sig = hmac.new(AUTH_SECRET.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"

def read_auth_cookie():
    token = request.cookies.get(AUTH_COOKIE_NAME, "")
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(AUTH_SECRET.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(_b64u_decode(b64).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        return data
    except Exception:
        return None

def attach_auth_cookie(resp, role: str, user_id: str, email: str = ""):
    resp.set_cookie(
        AUTH_COOKIE_NAME,
        make_auth_cookie(role, user_id, email),
        max_age=86400 * 7,
        httponly=True,
        samesite="Lax",
        path="/"
    )
    return resp

def make_device_cookie(device_id: str) -> str:
    payload = json.dumps({
        "dev": device_id,
        "exp": int(time.time()) + (86400 * 365)
    }, separators=(",", ":")).encode("utf-8")
    b64 = _b64u_encode(payload)
    sig = hmac.new(AUTH_SECRET.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"

def read_device_cookie() -> str:
    token = request.cookies.get(DEVICE_COOKIE_NAME, "")
    if not token or "." not in token:
        return ""
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(AUTH_SECRET.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return ""
    try:
        data = json.loads(_b64u_decode(b64).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return ""
        return (data.get("dev") or "").strip()
    except Exception:
        return ""

def attach_device_cookie(resp, device_id: str):
    if device_id:
        resp.set_cookie(
            DEVICE_COOKIE_NAME,
            make_device_cookie(device_id),
            max_age=86400 * 365,
            httponly=True,
            samesite="Lax",
            path="/"
        )
    return resp

def is_same_bound_device(bound_device_id: str, client_device_id: str) -> bool:
    if not bound_device_id:
        return False
    cookie_dev = read_device_cookie()
    return (bool(client_device_id) and client_device_id == bound_device_id) or (bool(cookie_dev) and cookie_dev == bound_device_id)

def get_auth_user():
    claims = read_auth_cookie()
    if not claims:
        return None
    role = claims.get("role")
    uid = claims.get("id", "")
    conn = get_db()
    cursor = conn.cursor()
    if role == "student":
        cursor.execute("""
            SELECT usn, name, email, branch, semester, mobile, bound_device_id, device_name, auth_provider,
                   webauthn_cred_id, webauthn_pub_key, webauthn_sign_count, created_at
            FROM students WHERE usn = ?
        """, (uid,))
        row = cursor.fetchone()
        conn.close()
        return {"role": "student", "user": dict(row)} if row else None
    if role == "faculty":
        cursor.execute("""
            SELECT faculty_id, name, email, mobile, department, designation, subject, auth_provider, created_at
            FROM faculty WHERE faculty_id = ?
        """, (uid,))
        row = cursor.fetchone()
        conn.close()
        return {"role": "faculty", "user": dict(row)} if row else None
    conn.close()
    return None

def verify_google_id_token(credential: str):
    if not credential:
        raise ValueError("Missing Google credential token.")
    url = f"https://oauth2.googleapis.com/tokeninfo?id_token={urllib.parse.quote(credential)}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        info = json.loads(resp.read().decode("utf-8"))
    email = normalize_email(info.get("email", ""))
    verified = str(info.get("email_verified", "")).lower() == "true"
    if not email or not verified:
        raise ValueError("Google account email is missing or unverified.")
    if GOOGLE_CLIENT_ID and info.get("aud") != GOOGLE_CLIENT_ID:
        raise ValueError("Google token audience mismatch.")
    return {
        "email": email,
        "name": (info.get("name") or email.split("@")[0]).strip(),
        "sub": (info.get("sub") or "").strip(),
        "picture": (info.get("picture") or "").strip()
    }

# db setup

def _translate_sql_for_pg(sql: str) -> str:
    s = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
    s = s.replace("strftime('%Y-%m', created_at)", "to_char(created_at, 'YYYY-MM')")
    s = s.replace("strftime('%Y-%m', cs.created_at)", "to_char(cs.created_at, 'YYYY-MM')")
    if "INSERT OR IGNORE INTO" in s:
        s = s.replace("INSERT OR IGNORE INTO", "INSERT INTO") + " ON CONFLICT DO NOTHING"
    if "INSERT OR REPLACE INTO courses" in s:
        s = s.replace("INSERT OR REPLACE INTO courses", "INSERT INTO courses") + (
            " ON CONFLICT (course_code) DO UPDATE SET "
            "course_name = EXCLUDED.course_name, faculty_name = EXCLUDED.faculty_name, "
            "faculty_id = EXCLUDED.faculty_id, room_no = EXCLUDED.room_no, credits = EXCLUDED.credits"
        )
    return s.replace("?", "%s")

class _PgCursor:
    def __init__(self, cur):
        self._cur = cur
        self.lastrowid = None

    def execute(self, sql: str, params=()):
        pg_sql = _translate_sql_for_pg(sql)
        upper = pg_sql.strip().upper()
        needs_returning = upper.startswith("INSERT INTO DEVICE_REBINDING_TICKETS") and "RETURNING" not in upper
        if needs_returning:
            pg_sql = pg_sql.rstrip().rstrip(";") + " RETURNING ticket_id"
        self._cur.execute(pg_sql, params or ())
        if needs_returning:
            row = self._cur.fetchone()
            self.lastrowid = row["ticket_id"] if row else None
        return self

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def __getattr__(self, name):
        return getattr(self._cur, name)

class _PgConnection:
    def __init__(self, conn, pool=None):
        self._conn = conn
        self._pool = pool

    def cursor(self):
        return _PgCursor(self._conn.cursor(cursor_factory=RealDictCursor))

    def commit(self):
        self._conn.commit()

    def close(self):
        if self._pool is not None:
            try:
                if not self._conn.closed:
                    self._conn.rollback()
                self._pool.putconn(self._conn)
                return
            except Exception:
                pass
        try:
            self._conn.close()
        except Exception:
            pass

def _get_pg_pool():
    global _PG_POOL
    if _PG_POOL is None:
        with _PG_POOL_LOCK:
            if _PG_POOL is None:
                _PG_POOL = ThreadedConnectionPool(1, 15, DATABASE_URL)
    return _PG_POOL

def get_db():
    if USE_POSTGRES:
        if psycopg2 is None:
            raise RuntimeError("psycopg2-binary is required when DATABASE_URL is set.")
        pool = _get_pg_pool()
        conn = pool.getconn()
        if getattr(conn, "closed", 0):
            pool.putconn(conn, close=True)
            conn = pool.getconn()
        return _PgConnection(conn, pool)
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
    except Exception:
        pass
    return conn

def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()

def init_db():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS students (
        usn TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        email TEXT DEFAULT '',
        branch TEXT DEFAULT 'Computer Science & Engineering',
        semester TEXT DEFAULT '5th Sem',
        mobile TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        bound_device_id TEXT NOT NULL,
        device_name TEXT DEFAULT 'Registered Smartphone',
        auth_provider TEXT DEFAULT 'local',
        google_sub TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS faculty (
        faculty_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        email TEXT DEFAULT '',
        mobile TEXT NOT NULL,
        department TEXT DEFAULT 'Dept of Computer Science & Engineering',
        designation TEXT DEFAULT 'Assistant Professor',
        subject TEXT DEFAULT 'Computer Science',
        password_hash TEXT NOT NULL,
        auth_provider TEXT DEFAULT 'local',
        google_sub TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS class_sessions (
        session_id TEXT PRIMARY KEY,
        faculty_id TEXT NOT NULL,
        subject_code TEXT NOT NULL,
        subject_name TEXT NOT NULL,
        room_no TEXT NOT NULL,
        frequency_khz REAL DEFAULT 17.5,
        secret_seed TEXT NOT NULL,
        is_active INTEGER DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS attendance_records (
        record_id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        usn TEXT NOT NULL,
        student_name TEXT NOT NULL,
        subject_code TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        status TEXT NOT NULL,
        device_id TEXT NOT NULL,
        device_verified INTEGER DEFAULT 1,
        acoustic_token TEXT NOT NULL,
        FOREIGN KEY (usn) REFERENCES students(usn),
        FOREIGN KEY (session_id) REFERENCES class_sessions(session_id)
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS courses (
        course_code TEXT PRIMARY KEY,
        course_name TEXT NOT NULL,
        faculty_name TEXT NOT NULL,
        faculty_id TEXT NOT NULL,
        room_no TEXT NOT NULL,
        credits INTEGER DEFAULT 4
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS timetable (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        day_of_week TEXT NOT NULL,
        period_no INTEGER NOT NULL,
        course_code TEXT NOT NULL,
        course_name TEXT NOT NULL,
        faculty_name TEXT NOT NULL,
        room_no TEXT NOT NULL,
        start_time TEXT NOT NULL,
        end_time TEXT NOT NULL,
        is_lab INTEGER DEFAULT 0
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS device_rebinding_tickets (
        ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
        usn TEXT NOT NULL,
        student_name TEXT NOT NULL,
        old_device_id TEXT NOT NULL,
        new_device_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        status TEXT DEFAULT 'PENDING_HOD_APPROVAL',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (usn) REFERENCES students(usn)
    )
    """)

    ensure_column(cursor, "students", "email", "TEXT DEFAULT ''")
    ensure_column(cursor, "students", "auth_provider", "TEXT DEFAULT 'local'")
    ensure_column(cursor, "students", "google_sub", "TEXT DEFAULT ''")
    ensure_column(cursor, "students", "webauthn_cred_id", "TEXT DEFAULT ''")
    ensure_column(cursor, "students", "webauthn_pub_key", "TEXT DEFAULT ''")
    ensure_column(cursor, "students", "webauthn_sign_count", "INTEGER DEFAULT 0")
    ensure_column(cursor, "attendance_records", "selfie_data", "TEXT DEFAULT ''")
    ensure_column(cursor, "faculty", "email", "TEXT DEFAULT ''")
    ensure_column(cursor, "faculty", "auth_provider", "TEXT DEFAULT 'local'")
    ensure_column(cursor, "faculty", "google_sub", "TEXT DEFAULT ''")

    try:
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_students_email_unique ON students(LOWER(email)) WHERE TRIM(email) != ''")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_faculty_email_unique ON faculty(LOWER(email)) WHERE TRIM(email) != ''")
    except Exception:
        pass

    conn.commit()
    conn.close()

# init db
init_db()

# totp engine

TOKEN_WINDOW_SECONDS = 15

def get_current_totp(secret_seed: str, step_offset: int = 0) -> str:
    """
    Computes a 4-hex-digit cryptographic token based on the secret seed
    and current 15-second epoch window.
    """
    time_step = int(time.time() // TOKEN_WINDOW_SECONDS) + step_offset
    message = f"{secret_seed}:{time_step}".encode("utf-8")
    digest = hmac.new(secret_seed.encode("utf-8"), message, hashlib.sha256).digest()
    code_int = int.from_bytes(digest[:2], "big")
    return f"{code_int:04X}"

def get_token_seconds_left() -> int:
    return TOKEN_WINDOW_SECONDS - int(time.time() % TOKEN_WINDOW_SECONDS)

def verify_totp(secret_seed: str, candidate: str) -> bool:
    """
    Accepts candidate if it matches current window or previous window (grace period).
    """
    clean_candidate = candidate.strip().upper().replace("#", "")
    for offset in [0, -1]:
        valid_token = get_current_totp(secret_seed, offset)
        if clean_candidate == valid_token:
            return True
    return False

# cors

@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type,Authorization"
    response.headers["Access-Control-Allow-Methods"] = "GET,PUT,POST,DELETE,OPTIONS"
    return response


# Clean Web Navigation Routes

@app.route("/")
def serve_index():
    return send_from_directory(BASE_DIR, "index.html")

@app.route("/login")
@app.route("/login.html")
def serve_student_login():
    return send_from_directory(BASE_DIR, "login.html")

@app.route("/register")
@app.route("/student_register.html")
def serve_student_register():
    return send_from_directory(BASE_DIR, "student_register.html")

@app.route("/attendance")
def serve_attendance():
    return send_from_directory(BASE_DIR, "student_attendance.html")

@app.route("/faculty/login")
@app.route("/lecturer/login")
@app.route("/lecturer_login.html")
def serve_faculty_login():
    return send_from_directory(BASE_DIR, "lecturer_login.html")

@app.route("/faculty")
@app.route("/faculty/console")
@app.route("/lecturer/console")
@app.route("/lecturer_console.html")
def serve_faculty_console():
    auth = get_auth_user()
    if not auth or auth["role"] != "faculty":
        return redirect("/faculty/login")
    return send_from_directory(BASE_DIR, "lecturer_console.html")

# 301 Permanent Redirects for legacy .html URLs
@app.route("/index.html")
def redirect_index():
    return redirect("/", code=301)

@app.route("/student_attendance.html")
def redirect_attendance():
    return redirect("/attendance", code=301)

@app.route("/database")
def serve_database_viewer():
    if not ALLOW_DB_VIEW:
        return jsonify({"error": "Forbidden"}), 403
    return send_from_directory(BASE_DIR, "database.html")

@app.route("/api/db/download")
def download_db():
    if not ALLOW_DB_VIEW:
        return jsonify({"error": "Forbidden"}), 403
    if os.path.exists(DB_PATH):
        return send_file(DB_PATH, as_attachment=True, download_name="sonicattend.db")
    return jsonify({"error": "Database file not found"}), 404

@app.route("/api/db/reset", methods=["POST"])
def reset_db_endpoint():
    if not ALLOW_DB_VIEW:
        return jsonify({"error": "Forbidden"}), 403
    try:
        conn = get_db()
        cursor = conn.cursor()
        tables = [
            'attendance_records',
            'device_rebinding_tickets',
            'class_sessions',
            'courses',
            'timetable',
            'students',
            'faculty'
        ]
        for t in tables:
            cursor.execute(f"DELETE FROM {t}")
        conn.commit()
        if not USE_POSTGRES:
            cursor.execute("VACUUM;")
        conn.close()
        return jsonify({
            "success": True,
            "message": "Database completely refreshed and cleared successfully. Ready for fresh testing."
        })
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500

@app.route("/api/admin/db/reset", methods=["POST"])
def admin_reset_db():
    admin_key = os.environ.get("SONIC_ADMIN_KEY", "").strip() or SONIC_ADMIN_KEY
    if not admin_key:
        return jsonify({"success": False, "message": "Set SONIC_ADMIN_KEY in Environment Variables to enable admin reset."}), 403
    data = request.get_json(silent=True) or {}
    provided = str(data.get("admin_key") or request.headers.get("X-Admin-Key") or "").strip()
    if not provided or not hmac.compare_digest(provided, admin_key):
        return jsonify({"success": False, "message": "Invalid Admin Key."}), 403
    try:
        conn = get_db()
        cursor = conn.cursor()
        for t in ['attendance_records', 'device_rebinding_tickets', 'class_sessions', 'courses', 'timetable', 'students', 'faculty']:
            cursor.execute(f"DELETE FROM {t}")
        conn.commit()
        conn.close()
        if os.path.exists(EXCEL_PATH):
            try:
                os.remove(EXCEL_PATH)
            except Exception:
                pass
        return jsonify({"success": True, "message": "All database tables cleared cleanly."})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/api/db/summary", methods=["GET"])
def db_summary():
    if not ALLOW_DB_VIEW:
        return jsonify({"error": "Forbidden"}), 403
    conn = get_db()
    cursor = conn.cursor()
    tables = ["students", "faculty", "courses", "class_sessions", "attendance_records", "device_rebinding_tickets"]
    counts = {t: cursor.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"] for t in tables}
    cursor.execute("SELECT usn, name, branch, semester, mobile, bound_device_id, created_at FROM students ORDER BY created_at DESC")
    students = [dict(r) for r in cursor.fetchall()]
    cursor.execute("SELECT record_id, session_id, usn, student_name, subject_code, timestamp, status, device_id FROM attendance_records ORDER BY record_id DESC LIMIT 50")
    attendance = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return jsonify({
        "status": "online",
        "database_file": "sonicattend.db",
        "counts": counts,
        "students": students,
        "recent_attendance": attendance
    })

@app.route("/logo.png")
@app.route("/faculty/logo.png")
@app.route("/attendance/logo.png")
def serve_logo_asset():
    return send_from_directory(BASE_DIR, "logo.png", mimetype="image/png")

@app.route("/app_logo.png")
@app.route("/faculty/app_logo.png")
@app.route("/attendance/app_logo.png")
def serve_app_logo_asset():
    return send_from_directory(BASE_DIR, "app_logo.png", mimetype="image/png")

@app.route("/favicon.png")
@app.route("/favicon.ico")
def serve_favicon_asset():
    return send_from_directory(BASE_DIR, "favicon.png", mimetype="image/png")

@app.route("/<path:filename>")
def serve_static(filename):
    if filename in PUBLIC_FILES and os.path.exists(os.path.join(BASE_DIR, filename)):
        return send_from_directory(BASE_DIR, filename)
    return jsonify({"error": "File not found"}), 404

# student routes

@app.route("/api/auth/config", methods=["GET"])
def auth_config():
    return jsonify({
        "success": True,
        "google_enabled": bool(GOOGLE_CLIENT_ID),
        "google_client_id": GOOGLE_CLIENT_ID
    })

@app.route("/api/auth/me", methods=["GET"])
def auth_me():
    auth = get_auth_user()
    if not auth:
        return jsonify({"success": False, "authenticated": False, "message": "Not signed in."}), 401
    user_payload = dict(auth["user"])
    if auth["role"] == "student":
        user_payload["biometric_enrolled"] = bool(user_payload.get("webauthn_cred_id"))
        user_payload.pop("webauthn_pub_key", None)
    return jsonify({
        "success": True,
        "authenticated": True,
        "role": auth["role"],
        "user": user_payload
    })

@app.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    resp = jsonify({"success": True, "message": "Signed out successfully."})
    resp.set_cookie(AUTH_COOKIE_NAME, "", max_age=0, httponly=True, samesite="Lax", path="/")
    return resp

# webauthn biometric passkey helpers & endpoints

WEBAUTHN_CHALLENGE_COOKIE = "sonic_webauthn_ch"

def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

def _b64url_decode(val: str) -> bytes:
    s = str(val or "").strip()
    pad = "=" * ((4 - (len(s) % 4)) % 4)
    return base64.urlsafe_b64decode(s + pad)

def _cbor_read(buf: bytes, idx: int = 0):
    if idx >= len(buf):
        raise ValueError("Unexpected end of CBOR data")
    initial = buf[idx]
    idx += 1
    major = initial >> 5
    addl = initial & 0x1F

    def read_uint(a, pos):
        if a < 24:
            return a, pos
        if a == 24:
            return buf[pos], pos + 1
        if a == 25:
            return int.from_bytes(buf[pos:pos + 2], "big"), pos + 2
        if a == 26:
            return int.from_bytes(buf[pos:pos + 4], "big"), pos + 4
        if a == 27:
            return int.from_bytes(buf[pos:pos + 8], "big"), pos + 8
        raise ValueError(f"Unsupported CBOR length info: {a}")

    if major == 0:
        return read_uint(addl, idx)
    if major == 1:
        val, idx = read_uint(addl, idx)
        return -1 - val, idx
    if major == 2:
        length, idx = read_uint(addl, idx)
        return buf[idx:idx + length], idx + length
    if major == 3:
        length, idx = read_uint(addl, idx)
        return buf[idx:idx + length].decode("utf-8", errors="replace"), idx + length
    if major == 4:
        length, idx = read_uint(addl, idx)
        arr = []
        for _ in range(length):
            item, idx = _cbor_read(buf, idx)
            arr.append(item)
        return arr, idx
    if major == 5:
        length, idx = read_uint(addl, idx)
        mp = {}
        for _ in range(length):
            k, idx = _cbor_read(buf, idx)
            v, idx = _cbor_read(buf, idx)
            mp[k] = v
        return mp, idx
    if major == 6:
        _, idx = read_uint(addl, idx)
        return _cbor_read(buf, idx)
    if major == 7:
        if addl == 20:
            return False, idx
        if addl == 21:
            return True, idx
        if addl in (22, 23):
            return None, idx
        raise ValueError(f"Unsupported CBOR simple value: {addl}")
    raise ValueError(f"Unsupported CBOR major type: {major}")

def _cose_to_pem(cose: dict) -> str:
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from cryptography.hazmat.primitives import serialization

    kty = cose.get(1)
    if kty == 2:  # EC2 (P-256)
        crv = cose.get(-1)
        if crv != 1:
            raise ValueError("Only P-256 EC2 keys are supported.")
        x = int.from_bytes(cose[-2], "big")
        y = int.from_bytes(cose[-3], "big")
        pub = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    elif kty == 3:  # RSA (RS256)
        n = int.from_bytes(cose[-1], "big")
        e = int.from_bytes(cose[-2], "big")
        pub = rsa.RSAPublicNumbers(e, n).public_key()
    else:
        raise ValueError(f"Unsupported COSE key type: {kty}")
    return pub.public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")

def _verify_webauthn_signature(pem_str: str, auth_data: bytes, client_data_bytes: bytes, signature: bytes):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa, padding

    pub = serialization.load_pem_public_key(pem_str.encode("ascii"))
    signed_data = auth_data + hashlib.sha256(client_data_bytes).digest()
    if isinstance(pub, ec.EllipticCurvePublicKey):
        pub.verify(signature, signed_data, ec.ECDSA(hashes.SHA256()))
    elif isinstance(pub, rsa.RSAPublicKey):
        pub.verify(signature, signed_data, padding.PKCS1v15(), hashes.SHA256())
    else:
        raise ValueError("Unsupported public key type.")

def _get_rp_id() -> str:
    host = (request.host or "localhost").split(":")[0].strip().lower()
    return host or "localhost"

def _sign_webauthn_payload(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = _b64url_encode(raw)
    sig = hmac.new(AUTH_SECRET.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"

def _verify_webauthn_payload(token: str) -> dict:
    if not token or "." not in token:
        return {}
    b64, sig = token.split(".", 1)
    expected = hmac.new(AUTH_SECRET.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return {}
    try:
        payload = json.loads(_b64url_decode(b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return {}
        return payload
    except Exception:
        return {}

def _verify_biometric_token(token: str, usn: str, bound_device_id: str) -> bool:
    payload = _verify_webauthn_payload(token)
    if not payload or payload.get("kind") != "bio_proof":
        return False
    if payload.get("usn") != usn:
        return False
    return is_same_bound_device(bound_device_id, payload.get("dev", ""))

@app.route("/api/webauthn/register/options", methods=["POST"])
def webauthn_register_options():
    auth = get_auth_user()
    if not auth or auth["role"] != "student":
        return jsonify({"success": False, "error": "Sign in as a student first to enroll fingerprint."}), 401
    stu = auth["user"]
    rp_id = _get_rp_id()
    challenge_b64 = _b64url_encode(os.urandom(32))
    exclude = []
    if stu.get("webauthn_cred_id"):
        exclude.append({
            "type": "public-key",
            "id": stu["webauthn_cred_id"],
            "transports": ["internal"]
        })

    options = {
        "challenge": challenge_b64,
        "rp": {"id": rp_id, "name": "SonicAttend"},
        "user": {
            "id": _b64url_encode(stu["usn"].encode("utf-8")),
            "name": stu.get("email") or stu["usn"],
            "displayName": stu.get("name") or stu["usn"]
        },
        "pubKeyCredParams": [
            {"type": "public-key", "alg": -7},
            {"type": "public-key", "alg": -257}
        ],
        "excludeCredentials": exclude,
        "authenticatorSelection": {
            "authenticatorAttachment": "platform",
            "residentKey": "preferred",
            "userVerification": "required"
        },
        "timeout": 60000,
        "attestation": "none"
    }
    ch_cookie = _sign_webauthn_payload({
        "kind": "register",
        "challenge": challenge_b64,
        "usn": stu["usn"],
        "rp_id": rp_id,
        "exp": int(time.time()) + 180
    })
    resp = jsonify(options)
    resp.set_cookie(WEBAUTHN_CHALLENGE_COOKIE, ch_cookie, max_age=180, httponly=True, samesite="Lax", path="/")
    return resp

@app.route("/api/webauthn/register/verify", methods=["POST"])
def webauthn_register_verify():
    auth = get_auth_user()
    if not auth or auth["role"] != "student":
        return jsonify({"success": False, "error": "Student authentication required."}), 401
    stu = auth["user"]
    ch_data = _verify_webauthn_payload(request.cookies.get(WEBAUTHN_CHALLENGE_COOKIE, ""))
    if not ch_data or ch_data.get("kind") != "register" or ch_data.get("usn") != stu["usn"]:
        return jsonify({"success": False, "error": "Biometric registration session expired. Please retry."}), 400

    body = request.get_json() or {}
    resp_obj = body.get("response") or {}
    try:
        client_bytes = _b64url_decode(resp_obj.get("clientDataJSON", ""))
        client_data = json.loads(client_bytes.decode("utf-8"))
        if client_data.get("type") != "webauthn.create":
            raise ValueError("Invalid WebAuthn ceremony type.")
        if client_data.get("challenge") != ch_data["challenge"]:
            raise ValueError("Challenge mismatch.")

        att_obj, _ = _cbor_read(_b64url_decode(resp_obj.get("attestationObject", "")))
        auth_data = att_obj["authData"]
        rp_id = ch_data["rp_id"]
        if auth_data[:32] != hashlib.sha256(rp_id.encode("utf-8")).digest():
            raise ValueError("RP ID hash mismatch.")
        flags = auth_data[32]
        if not (flags & 0x01) or not (flags & 0x04):
            raise ValueError("Biometric user verification (fingerprint/PIN) is required.")
        if not (flags & 0x40):
            raise ValueError("Attested credential data missing.")
        sign_count = int.from_bytes(auth_data[33:37], "big")
        cred_id_len = int.from_bytes(auth_data[53:55], "big")
        cred_id_bytes = auth_data[55:55 + cred_id_len]
        cose_key, _ = _cbor_read(auth_data[55 + cred_id_len:])
        pub_pem = _cose_to_pem(cose_key)
        cred_id_b64 = _b64url_encode(cred_id_bytes)
    except Exception as exc:
        return jsonify({"success": False, "error": f"Biometric verification failed: {exc}"}), 400

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE students SET webauthn_cred_id = ?, webauthn_pub_key = ?, webauthn_sign_count = ? WHERE usn = ?",
        (cred_id_b64, pub_pem, sign_count, stu["usn"])
    )
    conn.commit()
    conn.close()

    resp = jsonify({
        "success": True,
        "biometric_enrolled": True,
        "message": f"Phone fingerprint passkey bound to {stu['usn']}."
    })
    resp.set_cookie(WEBAUTHN_CHALLENGE_COOKIE, "", max_age=0, httponly=True, samesite="Lax", path="/")
    return resp

@app.route("/api/webauthn/auth/options", methods=["POST"])
def webauthn_auth_options():
    auth = get_auth_user()
    if not auth or auth["role"] != "student":
        return jsonify({"success": False, "error": "Sign in as a student first."}), 401
    stu = auth["user"]
    cred_id = (stu.get("webauthn_cred_id") or "").strip()
    if not cred_id:
        return jsonify({
            "success": False,
            "error_code": "biometric_not_enrolled",
            "error": "No fingerprint passkey enrolled for this student yet."
        }), 404

    rp_id = _get_rp_id()
    challenge_b64 = _b64url_encode(os.urandom(32))
    options = {
        "challenge": challenge_b64,
        "rpId": rp_id,
        "allowCredentials": [{
            "type": "public-key",
            "id": cred_id,
            "transports": ["internal"]
        }],
        "userVerification": "required",
        "timeout": 60000
    }
    ch_cookie = _sign_webauthn_payload({
        "kind": "auth",
        "challenge": challenge_b64,
        "usn": stu["usn"],
        "rp_id": rp_id,
        "exp": int(time.time()) + 180
    })
    resp = jsonify(options)
    resp.set_cookie(WEBAUTHN_CHALLENGE_COOKIE, ch_cookie, max_age=180, httponly=True, samesite="Lax", path="/")
    return resp

@app.route("/api/webauthn/auth/verify", methods=["POST"])
def webauthn_auth_verify():
    auth = get_auth_user()
    if not auth or auth["role"] != "student":
        return jsonify({"success": False, "error": "Student authentication required."}), 401
    stu = auth["user"]
    ch_data = _verify_webauthn_payload(request.cookies.get(WEBAUTHN_CHALLENGE_COOKIE, ""))
    if not ch_data or ch_data.get("kind") != "auth" or ch_data.get("usn") != stu["usn"]:
        return jsonify({"success": False, "error": "Fingerprint challenge expired. Please try again."}), 400

    body = request.get_json() or {}
    cred_id = (body.get("id") or "").strip()
    if not cred_id or cred_id != (stu.get("webauthn_cred_id") or "").strip():
        return jsonify({"success": False, "error": "Fingerprint credential does not belong to this student."}), 404

    resp_obj = body.get("response") or {}
    try:
        client_bytes = _b64url_decode(resp_obj.get("clientDataJSON", ""))
        client_data = json.loads(client_bytes.decode("utf-8"))
        if client_data.get("type") != "webauthn.get":
            raise ValueError("Invalid WebAuthn assertion type.")
        if client_data.get("challenge") != ch_data["challenge"]:
            raise ValueError("Challenge mismatch.")

        auth_data = _b64url_decode(resp_obj.get("authenticatorData", ""))
        signature = _b64url_decode(resp_obj.get("signature", ""))
        rp_id = ch_data["rp_id"]
        if auth_data[:32] != hashlib.sha256(rp_id.encode("utf-8")).digest():
            raise ValueError("RP ID hash mismatch.")
        flags = auth_data[32]
        if not (flags & 0x01) or not (flags & 0x04):
            raise ValueError("Fingerprint/biometric verification flag missing.")
        sign_count = int.from_bytes(auth_data[33:37], "big")
        _verify_webauthn_signature(stu["webauthn_pub_key"], auth_data, client_bytes, signature)
    except Exception as exc:
        return jsonify({"success": False, "error": f"Fingerprint assertion rejected: {exc}"}), 403

    if sign_count > 0:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("UPDATE students SET webauthn_sign_count = ? WHERE usn = ?", (sign_count, stu["usn"]))
        conn.commit()
        conn.close()

    bio_token = _sign_webauthn_payload({
        "kind": "bio_proof",
        "usn": stu["usn"],
        "dev": stu["bound_device_id"],
        "exp": int(time.time()) + 120
    })
    resp = jsonify({
        "success": True,
        "biometric_token": bio_token,
        "expires_in": 120,
        "message": "Fingerprint verified."
    })
    resp.set_cookie(WEBAUTHN_CHALLENGE_COOKIE, "", max_age=0, httponly=True, samesite="Lax", path="/")
    return resp

@app.route("/api/webauthn/login/options", methods=["POST"])
def webauthn_login_options():
    data = request.get_json() or {}
    identifier = (data.get("identifier") or data.get("email") or data.get("usn") or "").strip()
    device_id = (data.get("device_id") or "").strip()
    allow_credentials = []
    target_usn = ""

    if identifier:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT usn, bound_device_id, webauthn_cred_id FROM students WHERE usn = ? OR LOWER(email) = ?",
            (identifier.upper(), normalize_email(identifier))
        )
        stu = cursor.fetchone()
        conn.close()
        if not stu:
            return jsonify({"success": False, "error": f"No student account found for '{identifier}'."}), 404
        if not TEST_MODE and device_id and not is_same_bound_device(stu["bound_device_id"], device_id):
            return jsonify({
                "success": False,
                "error_code": "device_mismatch",
                "usn": stu["usn"],
                "bound_device_id": stu["bound_device_id"],
                "current_device_id": device_id,
                "error": f"Device mismatch: USN {stu['usn']} is bound to {stu['bound_device_id']}, not {device_id}."
            }), 403
        cred_id = (stu["webauthn_cred_id"] or "").strip()
        if not cred_id:
            return jsonify({
                "success": False,
                "error_code": "biometric_not_enrolled",
                "error": "No fingerprint enrolled for this account yet. Sign in with password first, then enable Fingerprint."
            }), 404
        target_usn = stu["usn"]
        allow_credentials.append({
            "type": "public-key",
            "id": cred_id,
            "transports": ["internal"]
        })

    rp_id = _get_rp_id()
    challenge_b64 = _b64url_encode(os.urandom(32))
    options = {
        "challenge": challenge_b64,
        "rpId": rp_id,
        "allowCredentials": allow_credentials,
        "userVerification": "required",
        "timeout": 60000
    }
    ch_cookie = _sign_webauthn_payload({
        "kind": "login",
        "challenge": challenge_b64,
        "usn": target_usn,
        "rp_id": rp_id,
        "exp": int(time.time()) + 180
    })
    resp = jsonify(options)
    resp.set_cookie(WEBAUTHN_CHALLENGE_COOKIE, ch_cookie, max_age=180, httponly=True, samesite="Lax", path="/")
    return resp

@app.route("/api/webauthn/login/verify", methods=["POST"])
def webauthn_login_verify():
    ch_data = _verify_webauthn_payload(request.cookies.get(WEBAUTHN_CHALLENGE_COOKIE, ""))
    if not ch_data or ch_data.get("kind") != "login":
        return jsonify({"success": False, "error": "Fingerprint login session expired. Please try again."}), 400

    body = request.get_json() or {}
    cred_id = (body.get("id") or "").strip()
    device_id = (body.get("device_id") or "").strip()
    if not cred_id:
        return jsonify({"success": False, "error": "Missing fingerprint credential ID."}), 400

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM students WHERE webauthn_cred_id = ?", (cred_id,))
    stu = cursor.fetchone()
    if not stu:
        conn.close()
        return jsonify({"success": False, "error": "Fingerprint not recognized on this server."}), 404

    if ch_data.get("usn") and stu["usn"] != ch_data["usn"]:
        conn.close()
        return jsonify({"success": False, "error": "Fingerprint does not match the entered student account."}), 403

    if not TEST_MODE and not is_same_bound_device(stu["bound_device_id"], device_id):
        conn.close()
        return jsonify({
            "success": False,
            "error_code": "device_mismatch",
            "usn": stu["usn"],
            "bound_device_id": stu["bound_device_id"],
            "current_device_id": device_id or "UNKNOWN",
            "error": f"Device mismatch: USN {stu['usn']} is bound to {stu['bound_device_id']}."
        }), 403

    resp_obj = body.get("response") or {}
    try:
        client_bytes = _b64url_decode(resp_obj.get("clientDataJSON", ""))
        client_data = json.loads(client_bytes.decode("utf-8"))
        if client_data.get("type") != "webauthn.get":
            raise ValueError("Invalid WebAuthn assertion type.")
        if client_data.get("challenge") != ch_data["challenge"]:
            raise ValueError("Challenge mismatch.")

        auth_data = _b64url_decode(resp_obj.get("authenticatorData", ""))
        signature = _b64url_decode(resp_obj.get("signature", ""))
        rp_id = ch_data["rp_id"]
        if auth_data[:32] != hashlib.sha256(rp_id.encode("utf-8")).digest():
            raise ValueError("RP ID hash mismatch.")
        flags = auth_data[32]
        if not (flags & 0x01) or not (flags & 0x04):
            raise ValueError("Fingerprint/biometric verification flag missing.")
        sign_count = int.from_bytes(auth_data[33:37], "big")
        _verify_webauthn_signature(stu["webauthn_pub_key"], auth_data, client_bytes, signature)
    except Exception as exc:
        conn.close()
        return jsonify({"success": False, "error": f"Fingerprint login rejected: {exc}"}), 403

    if sign_count > 0:
        cursor.execute("UPDATE students SET webauthn_sign_count = ? WHERE usn = ?", (sign_count, stu["usn"]))
        conn.commit()
    conn.close()

    stu_obj = {
        "usn": stu["usn"],
        "name": stu["name"],
        "email": stu["email"],
        "branch": stu["branch"],
        "semester": stu["semester"],
        "mobile": stu["mobile"],
        "bound_device_id": stu["bound_device_id"],
        "device_name": stu["device_name"],
        "auth_provider": stu["auth_provider"] or "local",
        "biometric_enrolled": True
    }
    resp = jsonify({
        "success": True,
        "role": "student",
        "student": stu_obj,
        "message": f"Fingerprint verified! Welcome back, {stu['name']}."
    })
    resp.set_cookie(WEBAUTHN_CHALLENGE_COOKIE, "", max_age=0, httponly=True, samesite="Lax", path="/")
    attach_device_cookie(resp, stu["bound_device_id"])
    return attach_auth_cookie(resp, "student", stu["usn"], stu["email"] or "")

@app.route("/api/auth/google", methods=["POST"])
def auth_google():
    if not GOOGLE_CLIENT_ID:
        return jsonify({
            "success": False,
            "message": "Google Sign-In is not configured on this server (GOOGLE_CLIENT_ID missing). Please use Email & Password."
        }), 503

    data = request.get_json() or {}
    credential = data.get("credential", "").strip()
    role = data.get("role", "student").strip().lower()
    device_id = data.get("device_id", "").strip()
    device_name = data.get("device_name", "Student Smartphone").strip()

    try:
        ginfo = verify_google_id_token(credential)
    except (ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
        return jsonify({"success": False, "message": f"Google verification failed: {exc}"}), 401

    email = ginfo["email"]
    sub = ginfo["sub"]
    gname = ginfo["name"]
    conn = get_db()
    cursor = conn.cursor()

    if role == "faculty":
        cursor.execute("SELECT * FROM faculty WHERE LOWER(email) = ? OR (google_sub != '' AND google_sub = ?)", (email, sub))
        fac = cursor.fetchone()
        if fac:
            if not fac["google_sub"] and sub:
                cursor.execute("UPDATE faculty SET google_sub = ?, auth_provider = ? WHERE faculty_id = ?", (sub, "google", fac["faculty_id"]))
                conn.commit()
            conn.close()
            fac_obj = {
                "faculty_id": fac["faculty_id"],
                "name": fac["name"],
                "email": fac["email"],
                "mobile": fac["mobile"],
                "department": fac["department"],
                "designation": fac["designation"],
                "subject": fac["subject"],
                "auth_provider": "google"
            }
            resp = jsonify({"success": True, "role": "faculty", "faculty": fac_obj, "message": f"Welcome, {fac['name']}!"})
            return attach_auth_cookie(resp, "faculty", fac["faculty_id"], email)

        mobile = data.get("mobile", "").strip()
        designation = data.get("designation", "Assistant Professor").strip()
        department = data.get("department", "Dept of Computer Science & Engineering").strip()
        subject = data.get("subject", "Classroom Session").strip()
        name = (data.get("name") or gname).strip()

        if not mobile:
            conn.close()
            return jsonify({
                "success": False,
                "needs_profile": True,
                "role": "faculty",
                "google_profile": {"email": email, "name": name, "sub": sub},
                "message": "Complete your faculty mobile and subject details to finish Google signup."
            }), 202

        cursor.execute("SELECT faculty_id FROM faculty WHERE mobile = ?", (mobile,))
        if cursor.fetchone():
            conn.close()
            return jsonify({"success": False, "message": "A faculty profile with this mobile number already exists."}), 409

        cursor.execute("SELECT COUNT(*) as cnt FROM faculty")
        cnt = cursor.fetchone()["cnt"] + 1
        initials = "".join([part[0].upper() for part in name.replace("Prof.", "").replace("Dr.", "").split()[:2]]) or "FC"
        faculty_id = f"VSM-CSE-{initials}{cnt:02d}"
        local_pwd = data.get("password", "").strip() or f"google:{sub}:{AUTH_SECRET}"

        cursor.execute("""
            INSERT INTO faculty (faculty_id, name, email, mobile, department, designation, subject, password_hash, auth_provider, google_sub)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'google', ?)
        """, (faculty_id, name, email, mobile, department, designation, subject, hash_password(local_pwd), sub))
        conn.commit()
        conn.close()

        fac_obj = {
            "faculty_id": faculty_id,
            "name": name,
            "email": email,
            "mobile": mobile,
            "department": department,
            "designation": designation,
            "subject": subject,
            "auth_provider": "google"
        }
        mail_info = send_registration_email_async("faculty", email, fac_obj)
        resp = jsonify({
            "success": True,
            "role": "faculty",
            "faculty": fac_obj,
            "email_queued": mail_info["queued"],
            "email_status": mail_info["status"],
            "message": f"Faculty {name} bound to Google ({email})."
        })
        resp.status_code = 201
        return attach_auth_cookie(resp, "faculty", faculty_id, email)

    cursor.execute("SELECT * FROM students WHERE LOWER(email) = ? OR (google_sub != '' AND google_sub = ?)", (email, sub))
    student = cursor.fetchone()
    if student:
        if not TEST_MODE:
            cookie_dev = read_device_cookie()
            if not device_id and not cookie_dev:
                conn.close()
                return jsonify({"success": False, "message": "Hardware device fingerprint is required."}), 400
            if not is_same_bound_device(student["bound_device_id"], device_id):
                conn.close()
                return jsonify({
                    "success": False,
                    "error_code": "device_mismatch",
                    "usn": student["usn"],
                    "email": student["email"],
                    "bound_device_id": student["bound_device_id"],
                    "current_device_id": device_id or cookie_dev,
                    "message": f"Hardware Device Mismatch: {student['usn']} ({student['email']}) is bound to device {student['bound_device_id']}, not this device ({device_id or cookie_dev}). Request a Device Re-binding Ticket for Lecturer approval."
                }), 403

        if not student["google_sub"] and sub:
            cursor.execute("UPDATE students SET google_sub = ?, auth_provider = ? WHERE usn = ?", (sub, "google", student["usn"]))
            conn.commit()
        conn.close()
        stu_obj = {
            "usn": student["usn"],
            "name": student["name"],
            "email": student["email"],
            "branch": student["branch"],
            "semester": student["semester"],
            "mobile": student["mobile"],
            "bound_device_id": student["bound_device_id"],
            "device_name": student["device_name"],
            "auth_provider": "google"
        }
        resp = jsonify({"success": True, "role": "student", "student": stu_obj, "message": f"Verified via Google on bound device {stu_obj['bound_device_id']}."})
        attach_device_cookie(resp, student["bound_device_id"])
        return attach_auth_cookie(resp, "student", student["usn"], email)

    usn = data.get("usn", "").strip().upper()
    mobile = data.get("mobile", "").strip()
    name = (data.get("name") or gname).strip()
    branch = data.get("branch", "Computer Science & Engineering").strip()
    semester = data.get("semester", "5th Sem").strip()

    if not usn or not mobile:
        conn.close()
        return jsonify({
            "success": False,
            "needs_profile": True,
            "role": "student",
            "google_profile": {"email": email, "name": name, "sub": sub},
            "message": "Enter your USN and Mobile number once to bind this Google account and phone."
        }), 202

    if not device_id:
        conn.close()
        return jsonify({"success": False, "message": "Hardware device fingerprint is required."}), 400

    cursor.execute("SELECT usn FROM students WHERE usn = ?", (usn,))
    if cursor.fetchone():
        conn.close()
        return jsonify({"success": False, "message": f"USN {usn} is already registered to another account."}), 409

    if not TEST_MODE:
        cursor.execute("SELECT usn, email FROM students WHERE bound_device_id = ?", (device_id,))
        dev_owner = cursor.fetchone()
        if dev_owner:
            conn.close()
            return jsonify({
                "success": False,
                "message": f"Device {device_id} is already bound to USN {dev_owner['usn']}. One phone can only bind to one student."
            }), 409

    local_pwd = data.get("password", "").strip() or f"google:{sub}:{AUTH_SECRET}"
    cursor.execute("""
        INSERT INTO students (usn, name, email, branch, semester, mobile, password_hash, bound_device_id, device_name, auth_provider, google_sub)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'google', ?)
    """, (usn, name, email, branch, semester, mobile, hash_password(local_pwd), device_id, device_name, sub))
    conn.commit()
    conn.close()

    stu_obj = {
        "usn": usn,
        "name": name,
        "email": email,
        "branch": branch,
        "semester": semester,
        "mobile": mobile,
        "bound_device_id": device_id,
        "device_name": device_name,
        "auth_provider": "google"
    }
    mail_info = send_registration_email_async("student", email, stu_obj)
    resp = jsonify({
        "success": True,
        "role": "student",
        "student": stu_obj,
        "email_queued": mail_info["queued"],
        "email_status": mail_info["status"],
        "message": f"Google account ({email}) bound to USN {usn} & device {device_id}."
    })
    resp.status_code = 201
    attach_device_cookie(resp, device_id)
    return attach_auth_cookie(resp, "student", usn, email)

@app.route("/api/student/register", methods=["POST"])
def student_register():
    data = request.get_json() or {}
    usn = data.get("usn", "").strip().upper()
    name = data.get("name", "").strip()
    email = normalize_email(data.get("email", ""))
    branch = data.get("branch", "Computer Science & Engineering").strip()
    semester = data.get("semester", "5th Sem").strip()
    mobile = data.get("mobile", "").strip()
    password = data.get("password", "").strip()
    device_id = data.get("device_id", "").strip()
    device_name = data.get("device_name", "Student Smartphone").strip()

    if not usn or not name or not email or not mobile or not password:
        return jsonify({"success": False, "message": "USN, Full Name, Email (Gmail), Mobile, and Password are required."}), 400

    if not is_valid_email(email):
        return jsonify({"success": False, "message": "Please enter a valid Email / Gmail address."}), 400

    if not device_id:
        return jsonify({"success": False, "message": "Hardware device fingerprint is missing. Reload and try again."}), 400

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT usn FROM students WHERE usn = ?", (usn,))
    if cursor.fetchone():
        conn.close()
        return jsonify({"success": False, "message": f"USN {usn} is already registered. Please sign in instead."}), 409

    cursor.execute("SELECT usn FROM students WHERE LOWER(email) = ?", (email,))
    if cursor.fetchone():
        conn.close()
        return jsonify({"success": False, "message": f"Email {email} is already bound to another student USN."}), 409

    if not TEST_MODE:
        cursor.execute("SELECT usn FROM students WHERE bound_device_id = ?", (device_id,))
        existing_dev = cursor.fetchone()
        if existing_dev:
            conn.close()
            return jsonify({
                "success": False,
                "message": f"This phone ({device_id}) is already bound to USN {existing_dev['usn']}. Strict 1-Device-per-Student binding enforced."
            }), 409

    cursor.execute("""
    INSERT INTO students (usn, name, email, branch, semester, mobile, password_hash, bound_device_id, device_name, auth_provider)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'local')
    """, (usn, name, email, branch, semester, mobile, hash_password(password), device_id, device_name))
    conn.commit()
    conn.close()

    student_obj = {
        "usn": usn,
        "name": name,
        "email": email,
        "branch": branch,
        "semester": semester,
        "mobile": mobile,
        "bound_device_id": device_id,
        "device_name": device_name,
        "auth_provider": "local"
    }
    mail_info = send_registration_email_async("student", email, student_obj)
    resp = jsonify({
        "success": True,
        "email_queued": mail_info["queued"],
        "email_status": mail_info["status"],
        "message": f"Account created! Confirmation email sent to {email}." if mail_info["queued"] else f"Account created! {email} and USN {usn} are now bound.",
        "student": student_obj
    })
    resp.status_code = 201
    attach_device_cookie(resp, device_id)
    return attach_auth_cookie(resp, "student", usn, email)

@app.route("/api/student/login", methods=["POST"])
def student_login():
    data = request.get_json() or {}
    identifier = (data.get("identifier") or data.get("email") or data.get("usn") or "").strip()
    password = data.get("password", "").strip()
    device_id = data.get("device_id", "").strip()

    if not identifier or not password:
        return jsonify({"success": False, "message": "Email (or USN) and Password are required."}), 400

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM students WHERE usn = ? OR LOWER(email) = ?",
        (identifier.upper(), normalize_email(identifier))
    )
    student = cursor.fetchone()
    conn.close()

    if not student:
        return jsonify({"success": False, "message": f"No student account found for '{identifier}'. Please register first."}), 404

    if student["password_hash"] != hash_password(password):
        msg = "Incorrect password. Please verify credentials."
        if student["auth_provider"] == "google":
            msg = "This account uses Google Sign-In. Click 'Continue with Google' or verify your password."
        return jsonify({"success": False, "message": msg}), 401

    if not TEST_MODE:
        cookie_dev = read_device_cookie()
        if not device_id and not cookie_dev:
            return jsonify({"success": False, "message": "Hardware device fingerprint could not be determined."}), 400
        if not is_same_bound_device(student["bound_device_id"], device_id):
            return jsonify({
                "success": False,
                "error_code": "device_mismatch",
                "usn": student["usn"],
                "email": student["email"],
                "bound_device_id": student["bound_device_id"],
                "current_device_id": device_id or cookie_dev,
                "message": f"Device Mismatch: USN {student['usn']} is hardware-bound to {student['bound_device_id']}, not this device ({device_id or cookie_dev}). Request a Device Re-bind Ticket for Lecturer approval."
            }), 403

    bound_id = student["bound_device_id"]
    student_obj = {
        "usn": student["usn"],
        "name": student["name"],
        "email": student["email"],
        "branch": student["branch"],
        "semester": student["semester"],
        "mobile": student["mobile"],
        "bound_device_id": bound_id,
        "device_name": student["device_name"],
        "auth_provider": student["auth_provider"]
    }
    resp = jsonify({
        "success": True,
        "message": f"Hardware Verified! Signed in on bound device {bound_id}.",
        "student": student_obj
    })
    attach_device_cookie(resp, bound_id)
    return attach_auth_cookie(resp, "student", student["usn"], student["email"] or "")

@app.route("/api/student/profile/<usn>", methods=["GET"])
def student_profile(usn):
    usn = usn.strip().upper()
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM students WHERE usn = ?", (usn,))
    student = cursor.fetchone()

    if not student:
        conn.close()
        return jsonify({"success": False, "message": "Student not found"}), 404

    cursor.execute("SELECT COUNT(*) as total_attended FROM attendance_records WHERE usn = ? AND status = 'PRESENT'", (usn,))
    attended = cursor.fetchone()["total_attended"]

    cursor.execute("SELECT COUNT(DISTINCT session_id) as total_sessions FROM class_sessions")
    total_sessions_row = cursor.fetchone()
    total_sessions = max(1, total_sessions_row["total_sessions"] if total_sessions_row else 1)

    cursor.execute("""
    SELECT r.record_id, r.session_id, r.subject_code, r.timestamp, r.status, r.device_id, r.acoustic_token, c.subject_name, c.room_no
    FROM attendance_records r
    LEFT JOIN class_sessions c ON r.session_id = c.session_id
    WHERE r.usn = ?
    ORDER BY r.record_id DESC
    LIMIT 20
    """, (usn,))
    recent_records = [dict(r) for r in cursor.fetchall()]
    conn.close()

    total_classes = max(total_sessions, attended, 1)
    percentage = round((attended / total_classes) * 100, 1)

    return jsonify({
        "success": True,
        "student": {
            "usn": student["usn"],
            "name": student["name"],
            "branch": student["branch"],
            "semester": student["semester"],
            "mobile": student["mobile"],
            "bound_device_id": student["bound_device_id"],
            "device_name": student["device_name"]
        },
        "attendance": {
            "attended": attended,
            "total": total_classes,
            "percentage": percentage,
            "is_compliant": percentage >= 75.0,
            "records": recent_records
        }
    })

@app.route("/api/student/history/<usn>", methods=["GET"])
def student_history(usn):
    usn = usn.strip().upper()
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
    SELECT r.record_id, r.session_id, r.subject_code, r.timestamp, r.status, r.device_id, r.acoustic_token, c.subject_name, c.room_no
    FROM attendance_records r
    LEFT JOIN class_sessions c ON r.session_id = c.session_id
    WHERE r.usn = ?
    ORDER BY r.record_id DESC
    """, (usn,))
    records = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return jsonify({"success": True, "usn": usn, "records": records})

@app.route("/api/courses", methods=["GET"])
def get_courses():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM courses ORDER BY course_code")
    courses = [dict(c) for c in cursor.fetchall()]
    conn.close()
    return jsonify({"success": True, "courses": courses})

@app.route("/api/timetable", methods=["GET"])
def get_timetable():
    day = request.args.get("day", "").strip().capitalize()
    if not day:
        
        day = datetime.now().strftime("%a")
        if day == "Sun":
            day = "Mon"
    
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM timetable WHERE day_of_week = ? ORDER BY period_no", (day[:3],))
    periods = [dict(p) for p in cursor.fetchall()]

    cursor.execute("SELECT * FROM class_sessions WHERE is_active = 1 LIMIT 1")
    active_session = cursor.fetchone()
    conn.close()

    return jsonify({
        "success": True,
        "selected_day": day[:3],
        "active_session": dict(active_session) if active_session else None,
        "periods": periods
    })

@app.route("/api/student/roster/<usn>", methods=["GET"])
def student_roster_summary(usn):
    usn = usn.strip().upper()
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM students WHERE usn = ?", (usn,))
    student = cursor.fetchone()
    if not student:
        cursor.execute("SELECT DISTINCT student_name FROM attendance_records WHERE usn = ? LIMIT 1", (usn,))
        rec_row = cursor.fetchone()
        if not rec_row:
            conn.close()
            return jsonify({
                "success": True,
                "student": {"usn": usn, "name": usn, "branch": "", "semester": "", "bound_device_id": "", "device_name": ""},
                "overall": {
                    "total_attended": 0,
                    "total_classes_held": 0,
                    "percentage": 0.0,
                    "current_month": datetime.now().strftime("%Y-%m"),
                    "month_attended": 0,
                    "month_held": 0,
                    "month_percentage": 0.0,
                    "is_compliant": True,
                    "vtu_status": "No classes recorded yet"
                },
                "subject_breakdown": [],
                "monthly_breakdown": [],
                "recent_logs": []
            })
        student = {
            "usn": usn,
            "name": rec_row["student_name"],
            "branch": "",
            "semester": "",
            "bound_device_id": "",
            "device_name": ""
        }

    # Build subject catalog from courses table AND any held class_sessions
    cursor.execute("SELECT course_code, course_name, faculty_name, faculty_id, room_no, credits FROM courses ORDER BY course_code")
    subjects_map = {}
    for c in cursor.fetchall():
        subjects_map[c["course_code"]] = {
            "course_code": c["course_code"],
            "course_name": c["course_name"],
            "faculty_name": c["faculty_name"],
            "room_no": c["room_no"],
            "credits": c["credits"]
        }

    cursor.execute("""
    SELECT DISTINCT cs.subject_code, cs.subject_name, cs.room_no, cs.faculty_id,
           COALESCE(f.name, cs.faculty_id, 'Subject Lecturer') as fac_name
    FROM class_sessions cs
    LEFT JOIN faculty f ON cs.faculty_id = f.faculty_id
    ORDER BY cs.subject_code
    """)
    for cs in cursor.fetchall():
        code = cs["subject_code"]
        if code not in subjects_map:
            subjects_map[code] = {
                "course_code": code,
                "course_name": cs["subject_name"] or code,
                "faculty_name": cs["fac_name"] or "Subject Lecturer",
                "room_no": cs["room_no"] or "",
                "credits": 4
            }

    current_month = datetime.now().strftime("%Y-%m")
    subject_breakdown = []
    total_attended = 0
    total_held = 0
    month_attended_total = 0
    month_held_total = 0

    for code, meta in subjects_map.items():
        cursor.execute("SELECT COUNT(DISTINCT session_id) as held FROM class_sessions WHERE subject_code = ?", (code,))
        held_count = cursor.fetchone()["held"] or 0

        cursor.execute("""
        SELECT COUNT(DISTINCT session_id) as att
        FROM attendance_records
        WHERE usn = ? AND subject_code = ? AND status = 'PRESENT'
        """, (usn, code))
        att_count = cursor.fetchone()["att"] or 0

        cursor.execute("""
        SELECT COUNT(DISTINCT session_id) as m_held
        FROM class_sessions
        WHERE subject_code = ? AND strftime('%Y-%m', created_at) = ?
        """, (code, current_month))
        m_held = cursor.fetchone()["m_held"] or 0

        cursor.execute("""
        SELECT COUNT(DISTINCT session_id) as m_att
        FROM attendance_records
        WHERE usn = ? AND subject_code = ? AND status = 'PRESENT' AND substr(timestamp, 1, 7) = ?
        """, (usn, code, current_month))
        m_att = cursor.fetchone()["m_att"] or 0

        total_attended += att_count
        total_held += held_count
        month_attended_total += m_att
        month_held_total += m_held

        pct = round((att_count / held_count) * 100, 1) if held_count > 0 else 0.0
        m_pct = round((m_att / m_held) * 100, 1) if m_held > 0 else 0.0

        subject_breakdown.append({
            "course_code": code,
            "course_name": meta["course_name"],
            "faculty_name": meta["faculty_name"],
            "room_no": meta["room_no"],
            "credits": meta["credits"],
            "attended": att_count,
            "total_held": held_count,
            "percentage": pct,
            "month_attended": m_att,
            "month_held": m_held,
            "month_percentage": m_pct,
            "is_compliant": (pct >= 75.0) if held_count > 0 else True,
            "status": "No Classes Yet" if held_count == 0 else ("Safe (>= 75%)" if pct >= 75.0 else "Shortage Warning (< 75%)")
        })

    overall_pct = round((total_attended / total_held) * 100, 1) if total_held > 0 else 0.0
    month_pct = round((month_attended_total / month_held_total) * 100, 1) if month_held_total > 0 else 0.0

    # Monthly overall trend across months with sessions
    cursor.execute("""
    SELECT strftime('%Y-%m', created_at) as ym, COUNT(DISTINCT session_id) as held
    FROM class_sessions
    GROUP BY ym
    ORDER BY ym DESC
    """)
    monthly_breakdown = []
    for m_row in cursor.fetchall():
        ym = m_row["ym"]
        if not ym:
            continue
        m_h = m_row["held"] or 0
        cursor.execute("""
        SELECT COUNT(DISTINCT session_id) as att
        FROM attendance_records
        WHERE usn = ? AND status = 'PRESENT' AND substr(timestamp, 1, 7) = ?
        """, (usn, ym))
        m_a = cursor.fetchone()["att"] or 0
        monthly_breakdown.append({
            "month": ym,
            "attended": m_a,
            "total_held": m_h,
            "percentage": round((m_a / m_h) * 100, 1) if m_h > 0 else 0.0
        })

    cursor.execute("""
    SELECT r.record_id, r.session_id, r.subject_code, r.timestamp, r.status, r.device_id, r.acoustic_token, c.subject_name, c.room_no
    FROM attendance_records r
    LEFT JOIN class_sessions c ON r.session_id = c.session_id
    WHERE r.usn = ? AND r.status = 'PRESENT'
    ORDER BY r.record_id DESC
    LIMIT 20
    """, (usn,))
    recent_logs = [dict(r) for r in cursor.fetchall()]

    conn.close()

    return jsonify({
        "success": True,
        "student": {
            "usn": student["usn"],
            "name": student["name"],
            "branch": student["branch"],
            "semester": student["semester"],
            "bound_device_id": student["bound_device_id"],
            "device_name": student["device_name"]
        },
        "overall": {
            "total_attended": total_attended,
            "total_classes_held": total_held,
            "percentage": overall_pct,
            "current_month": current_month,
            "month_attended": month_attended_total,
            "month_held": month_held_total,
            "month_percentage": month_pct,
            "is_compliant": (overall_pct >= 75.0) if total_held > 0 else True,
            "vtu_status": "No Classes Yet" if total_held == 0 else ("Eligible (>= 75%)" if overall_pct >= 75.0 else "Shortage Warning (< 75%)")
        },
        "subject_breakdown": subject_breakdown,
        "monthly_breakdown": monthly_breakdown,
        "recent_logs": recent_logs
    })

@app.route("/api/session/reset", methods=["POST"])
def session_reset():
    """Wipes live attendance records for a fresh demo session."""
    auth = get_auth_user()
    if not TEST_MODE and (not auth or auth["role"] != "faculty"):
        return jsonify({"success": False, "message": "Faculty authentication required."}), 401
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM attendance_records WHERE session_id NOT LIKE 'SES-HIST-%'")
    conn.commit()
    conn.close()
    try:
        sync_excel_workbook()
    except Exception:
        pass
    return jsonify({"success": True, "message": "Live session attendance records cleared. Roster reset to 0."})

# faculty routes

@app.route("/api/faculty/register", methods=["POST"])
def faculty_register():
    data = request.get_json() or {}
    name = data.get("name", "").strip()
    mobile = data.get("mobile", "").strip()
    designation = data.get("designation", "Assistant Professor").strip()
    email = normalize_email(data.get("email", ""))
    department = data.get("department", "Dept of Computer Science & Engineering").strip()
    subject = data.get("subject", "Classroom Session").strip()
    password = data.get("password", "").strip()

    if not name or not email or not mobile or not password:
        return jsonify({"success": False, "message": "Name, Email (Gmail), Mobile, and Password are required."}), 400

    if not is_valid_email(email):
        return jsonify({"success": False, "message": "Please enter a valid Email / Gmail address."}), 400

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT faculty_id FROM faculty WHERE LOWER(email) = ?", (email,))
    if cursor.fetchone():
        conn.close()
        return jsonify({"success": False, "message": f"Email {email} is already registered to a faculty account."}), 409

    cursor.execute("SELECT faculty_id FROM faculty WHERE mobile = ?", (mobile,))
    if cursor.fetchone():
        conn.close()
        return jsonify({"success": False, "message": "Faculty with this mobile is already registered."}), 409

    # Generate Official Faculty ID: VSM-CSE-SK01 style
    cursor.execute("SELECT COUNT(*) as cnt FROM faculty")
    cnt = cursor.fetchone()["cnt"] + 1
    initials = "".join([part[0].upper() for part in name.replace("Prof.", "").replace("Dr.", "").split()[:2]]) or "FC"
    faculty_id = f"VSM-CSE-{initials}{cnt:02d}"

    cursor.execute("""
    INSERT INTO faculty (faculty_id, name, email, mobile, department, designation, subject, password_hash, auth_provider)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'local')
    """, (faculty_id, name, email, mobile, department, designation, subject, hash_password(password)))
    conn.commit()
    conn.close()

    fac_obj = {
        "faculty_id": faculty_id,
        "name": name,
        "email": email,
        "mobile": mobile,
        "designation": designation,
        "department": department,
        "subject": subject,
        "auth_provider": "local"
    }
    mail_info = send_registration_email_async("faculty", email, fac_obj)
    resp = jsonify({
        "success": True,
        "email_queued": mail_info["queued"],
        "email_status": mail_info["status"],
        "message": f"Faculty {name} registered! Confirmation email sent to {email}." if mail_info["queued"] else f"Faculty {name} registered with ID: {faculty_id} ({email})",
        "faculty": fac_obj
    })
    resp.status_code = 201
    return attach_auth_cookie(resp, "faculty", faculty_id, email)

@app.route("/api/faculty/login", methods=["POST"])
def faculty_login():
    data = request.get_json() or {}
    identifier = (data.get("identifier") or data.get("email") or "").strip()
    password = data.get("password", "").strip()

    if not identifier or not password:
        return jsonify({"success": False, "message": "Email / Lecturer ID / Mobile and Password are required."}), 400

    clean_id = identifier.replace(" ", "").replace("-", "")

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM faculty 
        WHERE LOWER(email) = ?
           OR LOWER(faculty_id) = LOWER(?) OR mobile = ? 
           OR REPLACE(LOWER(faculty_id), '-', '') = LOWER(?) 
           OR REPLACE(mobile, '-', '') = ?
    """, (normalize_email(identifier), identifier, identifier, clean_id, clean_id))
    faculty = cursor.fetchone()
    conn.close()

    if not faculty:
        return jsonify({"success": False, "message": "Faculty account not found. Please register your faculty profile."}), 404

    if faculty["password_hash"] != hash_password(password):
        msg = "Incorrect faculty password. Please verify credentials."
        if faculty["auth_provider"] == "google":
            msg = "This faculty account uses Google Sign-In. Click 'Continue with Google' or check your password."
        return jsonify({"success": False, "message": msg}), 401

    fac_obj = {
        "faculty_id": faculty["faculty_id"],
        "name": faculty["name"],
        "email": faculty["email"],
        "mobile": faculty["mobile"],
        "department": faculty["department"],
        "designation": faculty["designation"],
        "subject": faculty["subject"],
        "auth_provider": faculty["auth_provider"]
    }
    resp = jsonify({
        "success": True,
        "message": "Faculty authenticated successfully.",
        "faculty": fac_obj
    })
    return attach_auth_cookie(resp, "faculty", faculty["faculty_id"], faculty["email"] or "")

# session routes

@app.route("/api/session/start", methods=["POST"])
def session_start():
    auth = get_auth_user()
    if not TEST_MODE and (not auth or auth["role"] != "faculty"):
        return jsonify({"success": False, "message": "Faculty authentication required to start broadcast."}), 401
    data = request.get_json() or {}
    faculty_id = data.get("faculty_id", "").strip()
    faculty_name = data.get("faculty_name", "").strip()
    if auth and auth["role"] == "faculty":
        faculty_id = auth["user"]["faculty_id"]
        if not faculty_name:
            faculty_name = auth["user"]["name"]
    subject_code = data.get("subject_code", "CLASS-01").strip()
    subject_name = data.get("subject_name", "Classroom Session").strip()
    room_no = data.get("room_no", "Classroom 1").strip()
    frequency_khz = float(data.get("frequency_khz", 17.5))

    conn = get_db()
    cursor = conn.cursor()

    # Look up course details from courses table if exists
    cursor.execute("SELECT * FROM courses WHERE course_code = ?", (subject_code,))
    course_row = cursor.fetchone()
    if course_row:
        subject_name = course_row["course_name"]
        room_no = course_row["room_no"]
        if not faculty_id and course_row["faculty_id"]:
            faculty_id = course_row["faculty_id"]
        if not faculty_name and course_row["faculty_name"]:
            faculty_name = course_row["faculty_name"]

    # Ensure explicit faculty_id is preserved and registered; only fall back if omitted
    fac_row = None
    if faculty_id:
        cursor.execute("SELECT * FROM faculty WHERE faculty_id = ?", (faculty_id,))
        fac_row = cursor.fetchone()
        if not fac_row:
            faculty_display_name = faculty_name or f"Faculty ({faculty_id})"
            cursor.execute("""
            INSERT INTO faculty (faculty_id, name, mobile, department, designation, subject, password_hash)
            VALUES (?, ?, '', 'Dept of Computer Science & Engineering', 'Lecturer', ?, ?)
            """, (faculty_id, faculty_display_name, subject_name, hash_password("facultyPass2026")))
            conn.commit()
    else:
        cursor.execute("SELECT * FROM faculty LIMIT 1")
        fac_row = cursor.fetchone()
        if fac_row:
            faculty_id = fac_row["faculty_id"]

    # Reuse an already-active or recent (<45 min) session for the same subject & lecturer
    # so re-broadcasting in the same lecture never inflates "Classes Held" from 1 to 2.
    force_new = bool(data.get("force_new", False))
    if not force_new:
        cursor.execute(
            "SELECT * FROM class_sessions WHERE subject_code = ? AND faculty_id = ? ORDER BY created_at DESC LIMIT 1",
            (subject_code, faculty_id)
        )
        existing_recent = cursor.fetchone()
        should_reuse = False
        if existing_recent:
            if existing_recent["is_active"]:
                should_reuse = True
            else:
                try:
                    seed_ts = int(str(existing_recent["secret_seed"]).rsplit("-", 1)[-1])
                    if (int(time.time()) - seed_ts) < 2700:
                        should_reuse = True
                except Exception:
                    pass
        if should_reuse:
            cursor.execute("UPDATE class_sessions SET is_active = 0 WHERE is_active = 1 AND session_id != ?", (existing_recent["session_id"],))
            cursor.execute(
                "UPDATE class_sessions SET is_active = 1, frequency_khz = ? WHERE session_id = ?",
                (frequency_khz, existing_recent["session_id"])
            )
            conn.commit()
            session_id = existing_recent["session_id"]
            secret_seed = existing_recent["secret_seed"]
            conn.close()
            return jsonify({
                "success": True,
                "message": f"Resumed active broadcast for {existing_recent['subject_name']} ({subject_code})",
                "session": {
                    "session_id": session_id,
                    "faculty_id": existing_recent["faculty_id"],
                    "subject_code": existing_recent["subject_code"],
                    "subject_name": existing_recent["subject_name"],
                    "room_no": existing_recent["room_no"],
                    "frequency_khz": frequency_khz,
                    "current_token": get_current_totp(secret_seed),
                    "seconds_left": get_token_seconds_left(),
                    "is_active": True
                }
            })

    # Deactivate existing sessions before starting a new one
    cursor.execute("UPDATE class_sessions SET is_active = 0 WHERE is_active = 1")

    rand_suffix = hashlib.md5(f"{time.time()}_{random.random()}".encode()).hexdigest()[:4].upper()
    session_id = f"SES-{datetime.now().strftime('%Y%m%d%H%M%S')}-{subject_code}-{rand_suffix}"
    secret_seed = f"SONIC-{session_id}-{int(time.time())}"

    cursor.execute("""
    INSERT INTO class_sessions (session_id, faculty_id, subject_code, subject_name, room_no, frequency_khz, secret_seed, is_active)
    VALUES (?, ?, ?, ?, ?, ?, ?, 1)
    """, (session_id, faculty_id, subject_code, subject_name, room_no, frequency_khz, secret_seed))
    conn.commit()
    conn.close()
    try:
        sync_excel_workbook()
    except Exception:
        pass

    current_token = get_current_totp(secret_seed)
    seconds_left = get_token_seconds_left()

    return jsonify({
        "success": True,
        "message": f"Acoustic broadcast started for {subject_name} ({subject_code}) in {room_no}",
        "session": {
            "session_id": session_id,
            "faculty_id": faculty_id,
            "subject_code": subject_code,
            "subject_name": subject_name,
            "room_no": room_no,
            "frequency_khz": frequency_khz,
            "current_token": current_token,
            "seconds_left": seconds_left,
            "is_active": True
        }
    })

@app.route("/api/session/stop", methods=["POST"])
def session_stop():
    auth = get_auth_user()
    if not TEST_MODE and (not auth or auth["role"] != "faculty"):
        return jsonify({"success": False, "message": "Faculty authentication required to stop broadcast."}), 401
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE class_sessions SET is_active = 0 WHERE is_active = 1")
    conn.commit()
    conn.close()
    return jsonify({"success": True, "message": "Classroom acoustic broadcast stopped."})

@app.route("/api/session/active", methods=["GET"])
def session_active():
    role = request.args.get("role", "student").strip().lower()
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM class_sessions WHERE is_active = 1 ORDER BY created_at DESC LIMIT 1")
    session = cursor.fetchone()
    conn.close()

    if not session:
        return jsonify({
            "is_active": False,
            "message": "No active lecture broadcast currently in progress. Waiting for lecturer."
        })

    secret_seed = session["secret_seed"]
    current_token = get_current_totp(secret_seed)
    seconds_left = get_token_seconds_left()

    resp = {
        "is_active": True,
        "session": {
            "session_id": session["session_id"],
            "faculty_id": session["faculty_id"],
            "subject_code": session["subject_code"],
            "subject_name": session["subject_name"],
            "room_no": session["room_no"],
            "frequency_khz": session["frequency_khz"],
            "seconds_left": seconds_left
        }
    }

    # CRITICAL: Token is EXCLUSIVELY for authenticated Lecturer Portal display and broadcast
    # Students or unauthenticated callers never receive the secret token over the network API
    if role == "faculty":
        auth = get_auth_user()
        if auth and auth["role"] == "faculty":
            resp["session"]["current_token"] = current_token

    return jsonify(resp)

# attendance routes

@app.route("/api/attendance/mark", methods=["POST"])
def attendance_mark():
    data = request.get_json() or {}
    usn = data.get("usn", "").strip().upper()
    token_candidate = data.get("token", "").strip().upper()
    device_id = data.get("device_id", "").strip()
    acoustic_detected = data.get("acoustic_detected", False)

    if not usn:
        return jsonify({"success": False, "message": "USN is required."}), 400

    conn = get_db()
    cursor = conn.cursor()

    auth = get_auth_user()
    if auth and auth["role"] == "student":
        if usn and auth["user"]["usn"] != usn:
            return jsonify({"success": False, "message": f"Signed-in student ({auth['user']['usn']}) cannot mark attendance for {usn}."}), 403
        usn = auth["user"]["usn"]

    cursor.execute("SELECT * FROM students WHERE usn = ?", (usn,))
    student = cursor.fetchone()
    if not student:
        if TEST_MODE:
            student_name = data.get("student_name") or f"Student ({usn})"
            cursor.execute("""
            INSERT OR IGNORE INTO students (usn, name, mobile, password_hash, bound_device_id)
            VALUES (?, ?, '', ?, ?)
            """, (usn, student_name, hash_password("student2026"), device_id or "DEV-UNKNOWN"))
            conn.commit()
            cursor.execute("SELECT * FROM students WHERE usn = ?", (usn,))
            student = cursor.fetchone()
        else:
            conn.close()
            return jsonify({
                "success": False,
                "message": f"USN {usn} is not registered. Please sign up with your Email & bind this device first."
            }), 403

    cursor.execute("SELECT * FROM class_sessions WHERE is_active = 1 ORDER BY created_at DESC LIMIT 1")
    session = cursor.fetchone()
    if not session:
        conn.close()
        return jsonify({
            "success": False,
            "message": "NO ACTIVE LECTURE: Lecturer has stopped or not started broadcast yet. Attendance can only be marked during active broadcast."
        }), 400

    session_id = session["session_id"]
    subject_code = session["subject_code"]
    secret_seed = session["secret_seed"]
    active_token = get_current_totp(secret_seed)

    cursor.execute("""
    SELECT * FROM attendance_records 
    WHERE session_id = ? AND usn = ? AND status = 'PRESENT'
    """, (session_id, usn))
    existing = cursor.fetchone()
    if existing:
        conn.close()
        return jsonify({
            "success": True,
            "already_marked": True,
            "message": f"Attendance already recorded for {usn} in {subject_code} at {existing['timestamp']}."
        })

    if not TEST_MODE:
        if not is_same_bound_device(student["bound_device_id"], device_id):
            conn.close()
            return jsonify({
                "success": False,
                "error_code": "device_mismatch",
                "bound_device_id": student["bound_device_id"],
                "current_device_id": device_id or "UNKNOWN",
                "message": f"Hardware Device Rejection: USN {usn} is bound to {student['bound_device_id']}, not {device_id or 'UNKNOWN'}. Proxy or unbound phone blocked."
            }), 403
        bound_device_id = student["bound_device_id"]
        if (student["webauthn_cred_id"] or "").strip():
            bio_token = (data.get("biometric_token") or "").strip()
            if not _verify_biometric_token(bio_token, usn, bound_device_id):
                conn.close()
                return jsonify({
                    "success": False,
                    "error_code": "biometric_required",
                    "message": "Fingerprint verification required on this phone to mark attendance."
                }), 403
    else:
        bound_device_id = device_id or student["bound_device_id"] or "DEV-UNBOUND"
        if device_id and device_id != student["bound_device_id"]:
            cursor.execute("UPDATE students SET bound_device_id = ? WHERE usn = ?", (bound_device_id, usn))
            conn.commit()

    if token_candidate:
        token_candidate = token_candidate.lstrip("#").strip()

    if token_candidate:
        is_token_valid = verify_totp(secret_seed, token_candidate)
        if not is_token_valid:
            conn.close()
            return jsonify({
                "success": False,
                "message": "TOKEN MISMATCH"
            }), 400
        assigned_token = token_candidate
    else:
        if TEST_MODE:
            assigned_token = active_token
        else:
            conn.close()
            return jsonify({
                "success": False,
                "message": "TOKEN REQUIRED"
            }), 400

    selfie_data = str(data.get("selfie_data") or "").strip()
    if not selfie_data.startswith("data:image/jpeg;base64,") or len(selfie_data) > 60000:
        selfie_data = ""

    now_str = now_ist().strftime("%Y-%m-%d %I:%M:%S %p")
    cursor.execute("""
    INSERT INTO attendance_records (session_id, usn, student_name, subject_code, timestamp, status, device_id, device_verified, acoustic_token, selfie_data)
    VALUES (?, ?, ?, ?, ?, 'PRESENT', ?, 1, ?, ?)
    """, (session_id, usn, student["name"], subject_code, now_str, bound_device_id, assigned_token, selfie_data))
    conn.commit()
    conn.close()
    try:
        sync_excel_workbook()
    except Exception:
        pass

    return jsonify({
        "success": True,
        "message": f"ATTENDANCE VERIFIED: {student['name']} ({usn}) marked PRESENT in {subject_code}.",
        "attendance": {
            "usn": usn,
            "name": student["name"],
            "subject_code": subject_code,
            "timestamp": now_str,
            "status": "PRESENT",
            "token": assigned_token,
            "device_verified": True
        }
    })

# report routes

@app.route("/api/session/roster", methods=["GET"])
def session_roster():
    conn = get_db()
    cursor = conn.cursor()

    # Get active or most recent session
    cursor.execute("SELECT * FROM class_sessions WHERE is_active = 1 ORDER BY created_at DESC LIMIT 1")
    session = cursor.fetchone()
    if not session:
        cursor.execute("SELECT * FROM class_sessions ORDER BY created_at DESC LIMIT 1")
        session = cursor.fetchone()

    cursor.execute("SELECT usn, name, bound_device_id, branch, semester FROM students ORDER BY usn ASC")
    all_students = [dict(s) for s in cursor.fetchall()]
    total_students = len(all_students)
    today_prefix = now_ist().strftime("%Y-%m-%d")

    def _merge_pending_students(present_records, subj_code):
        seen = {r["usn"] for r in present_records}
        merged = list(present_records)
        for stu in all_students:
            if stu["usn"] not in seen:
                merged.append({
                    "record_id": None,
                    "usn": stu["usn"],
                    "student_name": stu["name"],
                    "subject_code": subj_code,
                    "timestamp": "--",
                    "status": "PENDING",
                    "device_id": stu["bound_device_id"],
                    "device_verified": False,
                    "acoustic_token": "--",
                    "selfie_data": "",
                    "branch": stu["branch"],
                    "semester": stu["semester"],
                })
        return merged

    if not session:
        cursor.execute("""
        SELECT r.record_id, r.usn, r.student_name, r.subject_code, r.timestamp, r.status, r.device_id, r.device_verified, r.acoustic_token, COALESCE(r.selfie_data, '') as selfie_data, s.branch, s.semester
        FROM attendance_records r
        LEFT JOIN students s ON r.usn = s.usn
        WHERE substr(r.timestamp, 1, 10) = ?
        ORDER BY r.record_id DESC
        """, (today_prefix,))
        raw_records = [dict(row) for row in cursor.fetchall()]
        conn.close()
        records = _merge_pending_students(raw_records, "CLASS-01")
        present_count = len([r for r in records if r["status"] == "PRESENT"])
        return jsonify({
            "success": True,
            "session": None,
            "records": records,
            "present_count": present_count,
            "total_students": total_students,
            "attendance_percentage": round((present_count / max(1, total_students)) * 100, 1) if total_students else 0.0
        })

    session_id = session["session_id"]
    subject_code = session["subject_code"]
    cursor.execute("""
    SELECT r.record_id, r.usn, r.student_name, r.subject_code, r.timestamp, r.status, r.device_id, r.device_verified, r.acoustic_token, COALESCE(r.selfie_data, '') as selfie_data, s.branch, s.semester
    FROM attendance_records r
    LEFT JOIN students s ON r.usn = s.usn
    WHERE r.session_id = ?
       OR (r.subject_code = ? AND substr(r.timestamp, 1, 10) = ?)
    ORDER BY r.record_id DESC
    """, (session_id, subject_code, today_prefix))
    raw_records = [dict(row) for row in cursor.fetchall()]
    seen_usns = set()
    present_records = []
    for row in raw_records:
        if row["usn"] not in seen_usns:
            seen_usns.add(row["usn"])
            present_records.append(row)

    conn.close()
    records = _merge_pending_students(present_records, subject_code)
    present_count = len([r for r in records if r["status"] == "PRESENT"])

    return jsonify({
        "success": True,
        "session": {
            "session_id": session["session_id"],
            "subject_code": session["subject_code"],
            "subject_name": session["subject_name"],
            "room_no": session["room_no"],
            "is_active": bool(session["is_active"])
        },
        "present_count": present_count,
        "total_students": total_students,
        "attendance_percentage": round((present_count / max(1, total_students)) * 100, 1) if total_students else 0.0,
        "records": records
    })

@app.route("/api/export/vtu-report", methods=["GET"])
def export_vtu_report():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
    SELECT r.usn, r.student_name, r.subject_code, r.timestamp, r.status, r.device_id, r.acoustic_token
    FROM attendance_records r
    ORDER BY r.timestamp DESC
    """)
    records = cursor.fetchall()
    conn.close()

    output = io.StringIO()
    writer = csv.writer(output)

    # Official VTU Report Header
    writer.writerow(["VISVESVARAYA TECHNOLOGICAL UNIVERSITY, BELAGAVI"])
    writer.writerow(["VSM's S.R. KITTOOR INSTITUTE OF TECHNOLOGY, NIPANI"])
    writer.writerow(["DEPARTMENT OF COMPUTER SCIENCE & ENGINEERING"])
    writer.writerow(["ACADEMIC ATTENDANCE AUDIT SHEET - ULTRASONIC FSK VERIFIED"])
    writer.writerow([])
    writer.writerow(["Sl No", "University Seat No (USN)", "Student Name", "Course Code", "Verified Timestamp", "Attendance Status", "Bound Hardware ID", "Acoustic Token"])

    for idx, r in enumerate(records, 1):
        writer.writerow([idx, r["usn"], r["student_name"], r["subject_code"], r["timestamp"], r["status"], r["device_id"], r["acoustic_token"]])

    output.seek(0)
    filename = f"VTU_Attendance_Report_{now_ist().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename={filename}"}
    )

def sync_excel_workbook(out_stream=None, filter_subject=None, filter_month=None):
    """
    Generates/updates a formatted multi-sheet Excel workbook (.xlsx) containing:
    1. Daily Attendance Log (every ultrasonic attendance mark)
    2. Subject & Monthly Avg (per-subject, per-lecturer, per-month averages with Excel formulas)
    3. Student Overall Avg (overall average across all subjects)
    """
    conn = get_db()
    cursor = conn.cursor()

    # Load course and faculty metadata
    cursor.execute("SELECT course_code, course_name, faculty_name, room_no FROM courses")
    course_meta = {r["course_code"]: dict(r) for r in cursor.fetchall()}

    cursor.execute("SELECT faculty_id, name FROM faculty")
    faculty_names = {r["faculty_id"]: r["name"] for r in cursor.fetchall()}

    cursor.execute("SELECT usn, name, branch, semester FROM students ORDER BY usn ASC")
    all_students = {r["usn"]: dict(r) for r in cursor.fetchall()}

    # Query detailed attendance logs
    log_query = """
    SELECT r.record_id, r.session_id, r.usn, r.student_name, r.subject_code,
           r.timestamp, r.status, r.device_id, r.acoustic_token,
           cs.subject_name, cs.faculty_id, cs.room_no
    FROM attendance_records r
    LEFT JOIN class_sessions cs ON r.session_id = cs.session_id
    WHERE 1=1
    """
    params = []
    if filter_subject:
        log_query += " AND r.subject_code = ?"
        params.append(filter_subject.strip().upper())
    if filter_month:
        log_query += " AND substr(r.timestamp, 1, 7) = ?"
        params.append(filter_month.strip())
    log_query += " ORDER BY r.record_id DESC"
    cursor.execute(log_query, params)
    log_rows = [dict(r) for r in cursor.fetchall()]

    # Held sessions grouped by (subject_code, faculty_id, month)
    sess_query = """
    SELECT subject_code, MAX(subject_name) as subject_name, faculty_id, MAX(room_no) as room_no,
           strftime('%Y-%m', created_at) as ym,
           COUNT(DISTINCT session_id) as held_count
    FROM class_sessions
    WHERE 1=1
    """
    s_params = []
    if filter_subject:
        sess_query += " AND subject_code = ?"
        s_params.append(filter_subject.strip().upper())
    if filter_month:
        sess_query += " AND strftime('%Y-%m', created_at) = ?"
        s_params.append(filter_month.strip())
    sess_query += " GROUP BY subject_code, faculty_id, ym ORDER BY ym DESC, subject_code ASC"
    cursor.execute(sess_query, s_params)
    session_groups = [dict(r) for r in cursor.fetchall()]

    # Map attended distinct sessions per (usn, subject_code, faculty_id, month) joined via session_id
    cursor.execute("""
    SELECT r.usn,
           COALESCE(cs.subject_code, r.subject_code) as subject_code,
           COALESCE(cs.faculty_id, '') as faculty_id,
           COALESCE(strftime('%Y-%m', cs.created_at), substr(r.timestamp, 1, 7)) as ym,
           COUNT(DISTINCT r.session_id) as att_count
    FROM attendance_records r
    LEFT JOIN class_sessions cs ON r.session_id = cs.session_id
    WHERE r.status = 'PRESENT'
    GROUP BY r.usn, COALESCE(cs.subject_code, r.subject_code), COALESCE(cs.faculty_id, ''), COALESCE(strftime('%Y-%m', cs.created_at), substr(r.timestamp, 1, 7))
    """)
    att_map = {}
    for r in cursor.fetchall():
        key = (r["usn"], r["subject_code"], r["faculty_id"] or "", r["ym"])
        att_map[key] = att_map.get(key, 0) + (r["att_count"] or 0)

    conn.close()

    target = out_stream if out_stream is not None else EXCEL_PATH
    wb = xlsxwriter.Workbook(target, {"in_memory": out_stream is not None})

    # Formats
    hdr_fmt = wb.add_format({"bold": True, "bg_color": "#0F172A", "font_color": "#FFFFFF", "border": 1, "align": "center", "valign": "vcenter"})
    title_fmt = wb.add_format({"bold": True, "font_size": 13, "font_color": "#065F46"})
    sub_fmt = wb.add_format({"italic": True, "font_size": 10, "font_color": "#475569"})
    cell_fmt = wb.add_format({"border": 1, "valign": "vcenter"})
    center_fmt = wb.add_format({"border": 1, "align": "center", "valign": "vcenter"})
    pct_fmt = wb.add_format({"border": 1, "align": "center", "valign": "vcenter", "num_format": "0.0\"%\""})
    safe_fmt = wb.add_format({"border": 1, "align": "center", "bold": True, "bg_color": "#DCFCE7", "font_color": "#166534"})
    warn_fmt = wb.add_format({"border": 1, "align": "center", "bold": True, "bg_color": "#FEE2E2", "font_color": "#991B1B"})

    # Sheet 1: Daily Attendance Log
    ws_log = wb.add_worksheet("Daily Attendance Log")
    ws_log.write(0, 0, "SonicAttend — Verified Ultrasonic Attendance Log", title_fmt)
    ws_log.write(1, 0, f"Generated: {now_ist().strftime('%Y-%m-%d %I:%M %p')} • VSMSRKITE Nipani", sub_fmt)
    log_headers = ["Sl No", "Date", "Month", "USN", "Student Name", "Subject Code", "Subject Name", "Lecturer", "Room", "Timestamp", "Acoustic Token", "Device ID", "Status"]
    for col, h in enumerate(log_headers):
        ws_log.write(3, col, h, hdr_fmt)
        ws_log.set_column(col, col, 16)
    ws_log.set_column(0, 0, 8)
    ws_log.set_column(4, 4, 24)
    ws_log.set_column(6, 7, 24)
    ws_log.set_column(9, 9, 22)

    if log_rows:
        for idx, r in enumerate(log_rows, 1):
            row_idx = 3 + idx
            code = r["subject_code"]
            c_info = course_meta.get(code, {})
            subj_name = c_info.get("course_name") or r.get("subject_name") or code
            lec_name = c_info.get("faculty_name") or faculty_names.get(r.get("faculty_id"), r.get("faculty_id") or "Subject Lecturer")
            room = c_info.get("room_no") or r.get("room_no") or ""
            ts = r["timestamp"] or ""
            date_part = ts[:10] if len(ts) >= 10 else ""
            month_part = ts[:7] if len(ts) >= 7 else ""
            ws_log.write(row_idx, 0, idx, center_fmt)
            ws_log.write(row_idx, 1, date_part, center_fmt)
            ws_log.write(row_idx, 2, month_part, center_fmt)
            ws_log.write(row_idx, 3, r["usn"], center_fmt)
            ws_log.write(row_idx, 4, r["student_name"], cell_fmt)
            ws_log.write(row_idx, 5, code, center_fmt)
            ws_log.write(row_idx, 6, subj_name, cell_fmt)
            ws_log.write(row_idx, 7, lec_name, cell_fmt)
            ws_log.write(row_idx, 8, room, center_fmt)
            ws_log.write(row_idx, 9, ts, center_fmt)
            ws_log.write(row_idx, 10, f"#{r['acoustic_token']}", center_fmt)
            ws_log.write(row_idx, 11, r["device_id"], center_fmt)
            ws_log.write(row_idx, 12, r["status"], safe_fmt if r["status"] == "PRESENT" else warn_fmt)
    else:
        ws_log.write(4, 0, "No attendance records logged yet.", sub_fmt)

    # Sheet 2: Subject & Monthly Avg (Lecturer Summary + Student Breakdown)
    ws_mon = wb.add_worksheet("Subject & Monthly Avg")
    ws_mon.write(0, 0, "Subject-Wise & Lecturer-Wise Monthly Average Attendance", title_fmt)
    ws_mon.write(1, 0, "Part A: Lecturer & Subject Monthly Average  |  Part B: Student-Wise Subject Monthly Breakdown", sub_fmt)

    sum_headers = ["Subject Code", "Subject Name", "Lecturer", "Month", "Classes Held", "Enrolled Students", "Total Present", "Subject Monthly Avg %"]
    for col, h in enumerate(sum_headers):
        ws_mon.write(3, col, h, hdr_fmt)
        ws_mon.set_column(col, col, 17)
    ws_mon.set_column(1, 2, 24)

    mon_row_num = 4
    known_usns = sorted(all_students.keys())
    total_enrolled = len(known_usns)
    if session_groups:
        for sg in session_groups:
            code = sg["subject_code"]
            fac_id = sg.get("faculty_id") or ""
            ym = sg["ym"] or now_ist().strftime("%Y-%m")
            held = sg["held_count"] or 0
            c_info = course_meta.get(code, {})
            subj_name = c_info.get("course_name") or sg.get("subject_name") or code
            lec_name = c_info.get("faculty_name") or faculty_names.get(fac_id, fac_id or "Subject Lecturer")
            total_present_sg = sum(min(held, att_map.get((u, code, fac_id, ym), 0)) for u in known_usns)
            excel_r = mon_row_num + 1
            ws_mon.write(mon_row_num, 0, code, center_fmt)
            ws_mon.write(mon_row_num, 1, subj_name, cell_fmt)
            ws_mon.write(mon_row_num, 2, lec_name, cell_fmt)
            ws_mon.write(mon_row_num, 3, ym, center_fmt)
            ws_mon.write_number(mon_row_num, 4, held, center_fmt)
            ws_mon.write_number(mon_row_num, 5, total_enrolled, center_fmt)
            ws_mon.write_number(mon_row_num, 6, total_present_sg, center_fmt)
            ws_mon.write_formula(mon_row_num, 7, f"=IF(E{excel_r}*F{excel_r}>0, ROUND(G{excel_r}/(E{excel_r}*F{excel_r})*100, 1), 0)", pct_fmt)
            mon_row_num += 1
    else:
        ws_mon.write(mon_row_num, 0, "No lecture sessions recorded yet.", sub_fmt)
        mon_row_num += 1

    mon_row_num += 2
    ws_mon.write(mon_row_num, 0, "Student-Wise Subject & Lecturer Monthly Breakdown", title_fmt)
    mon_row_num += 1
    mon_headers = ["USN", "Student Name", "Subject Code", "Subject Name", "Lecturer", "Month", "Classes Attended", "Classes Held", "Monthly Avg %", "VTU Status (>=75%)"]
    for col, h in enumerate(mon_headers):
        ws_mon.write(mon_row_num, col, h, hdr_fmt)
        ws_mon.set_column(col, col, 17)
    ws_mon.set_column(1, 1, 24)
    ws_mon.set_column(3, 4, 24)
    mon_row_num += 1

    if known_usns and session_groups:
        for sg in session_groups:
            code = sg["subject_code"]
            fac_id = sg.get("faculty_id") or ""
            ym = sg["ym"] or now_ist().strftime("%Y-%m")
            held = sg["held_count"] or 0
            c_info = course_meta.get(code, {})
            subj_name = c_info.get("course_name") or sg.get("subject_name") or code
            lec_name = c_info.get("faculty_name") or faculty_names.get(fac_id, fac_id or "Subject Lecturer")
            for u in known_usns:
                st = all_students[u]
                att = min(held, att_map.get((u, code, fac_id, ym), 0))
                excel_r = mon_row_num + 1
                ws_mon.write(mon_row_num, 0, u, center_fmt)
                ws_mon.write(mon_row_num, 1, st["name"], cell_fmt)
                ws_mon.write(mon_row_num, 2, code, center_fmt)
                ws_mon.write(mon_row_num, 3, subj_name, cell_fmt)
                ws_mon.write(mon_row_num, 4, lec_name, cell_fmt)
                ws_mon.write(mon_row_num, 5, ym, center_fmt)
                ws_mon.write_number(mon_row_num, 6, att, center_fmt)
                ws_mon.write_number(mon_row_num, 7, held, center_fmt)
                ws_mon.write_formula(mon_row_num, 8, f"=IF(H{excel_r}>0, ROUND(G{excel_r}/H{excel_r}*100, 1), 0)", pct_fmt)
                ws_mon.write_formula(mon_row_num, 9, f'=IF(I{excel_r}>=75, "SAFE (>=75%)", "SHORTAGE (<75%)")', safe_fmt if (held == 0 or (att / held * 100) >= 75) else warn_fmt)
                mon_row_num += 1
    else:
        ws_mon.write(mon_row_num, 0, "No sessions or student attendance recorded yet.", sub_fmt)

    # Sheet 3: Student Overall Avg
    ws_ovr = wb.add_worksheet("Student Overall Avg")
    ws_ovr.write(0, 0, "Student Overall Attendance Average (All Subjects Combined)", title_fmt)
    ws_ovr.write(1, 0, "Combined summary across all subjects & lecturers", sub_fmt)
    ovr_headers = ["USN", "Student Name", "Total Attended", "Total Held", "Overall Avg %", "VTU Compliance"]
    for col, h in enumerate(ovr_headers):
        ws_ovr.write(3, col, h, hdr_fmt)
        ws_ovr.set_column(col, col, 18)
    ws_ovr.set_column(1, 1, 24)

    total_held_all = sum((sg["held_count"] or 0) for sg in session_groups)
    if known_usns:
        for idx, u in enumerate(known_usns):
            r_idx = 4 + idx
            excel_r = r_idx + 1
            st = all_students[u]
            total_att_u = sum(
                min(sg["held_count"] or 0, att_map.get((u, sg["subject_code"], sg.get("faculty_id") or "", sg["ym"] or now_ist().strftime("%Y-%m")), 0))
                for sg in session_groups
            )
            ws_ovr.write(r_idx, 0, u, center_fmt)
            ws_ovr.write(r_idx, 1, st["name"], cell_fmt)
            ws_ovr.write_number(r_idx, 2, total_att_u, center_fmt)
            ws_ovr.write_number(r_idx, 3, total_held_all, center_fmt)
            ws_ovr.write_formula(r_idx, 4, f"=IF(D{excel_r}>0, ROUND(C{excel_r}/D{excel_r}*100, 1), 0)", pct_fmt)
            ws_ovr.write_formula(r_idx, 5, f'=IF(E{excel_r}>=75, "ELIGIBLE (>=75%)", "SHORTAGE (<75%)")', safe_fmt if (total_held_all == 0 or (total_att_u / total_held_all * 100) >= 75) else warn_fmt)
        avg_row = 4 + len(known_usns)
        ws_ovr.write(avg_row, 0, "CLASS AVG", hdr_fmt)
        ws_ovr.write(avg_row, 1, f"{len(known_usns)} Students", hdr_fmt)
        ws_ovr.write_formula(avg_row, 2, f"=SUM(C5:C{avg_row})", center_fmt)
        ws_ovr.write_number(avg_row, 3, total_held_all * len(known_usns), center_fmt)
        ws_ovr.write_formula(avg_row, 4, f"=ROUND(AVERAGE(E5:E{avg_row}), 1)", pct_fmt)
        ws_ovr.write_formula(avg_row, 5, f'=IF(E{avg_row + 1}>=75, "HEALTHY (>=75%)", "LOW (<75%)")', center_fmt)
    else:
        ws_ovr.write(4, 0, "No student attendance recorded yet.", sub_fmt)

    wb.close()

@app.route("/api/export/excel", methods=["GET"])
def export_excel_workbook():
    filter_subject = request.args.get("subject_code", "").strip() or None
    filter_month = request.args.get("month", "").strip() or None
    buf = io.BytesIO()
    sync_excel_workbook(out_stream=buf, filter_subject=filter_subject, filter_month=filter_month)
    buf.seek(0)
    filename = f"SonicAttend_Attendance_{now_ist().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return send_file(
        buf,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

@app.route("/api/analytics/monthly", methods=["GET"])
def analytics_monthly():
    """Returns per-subject, per-lecturer, per-month attendance averages across all students."""
    month = request.args.get("month", "").strip() or datetime.now().strftime("%Y-%m")
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT course_code, course_name, faculty_name, room_no FROM courses ORDER BY course_code")
    courses = {r["course_code"]: dict(r) for r in cursor.fetchall()}

    cursor.execute("""
    SELECT cs.subject_code, MAX(cs.subject_name) as subject_name, cs.faculty_id,
           MAX(COALESCE(f.name, cs.faculty_id, 'Subject Lecturer')) as fac_name,
           COUNT(DISTINCT cs.session_id) as held_count
    FROM class_sessions cs
    LEFT JOIN faculty f ON cs.faculty_id = f.faculty_id
    WHERE strftime('%Y-%m', cs.created_at) = ?
    GROUP BY cs.subject_code, cs.faculty_id
    ORDER BY cs.subject_code ASC
    """, (month,))
    sess_rows = cursor.fetchall()
    subjects = []
    total_students = cursor.execute("SELECT COUNT(*) AS c FROM students").fetchone()["c"]

    for row in sess_rows:
        code = row["subject_code"]
        c_meta = courses.get(code, {})
        att_marks = cursor.execute("""
        SELECT COUNT(*) AS c FROM attendance_records
        WHERE subject_code = ? AND status = 'PRESENT' AND substr(timestamp, 1, 7) = ?
        """, (code, month)).fetchone()["c"]
        held = row["held_count"] or 0
        avg_pct = round((att_marks / max(1, held * max(1, total_students))) * 100, 1) if (held > 0 and total_students > 0) else 0.0
        subjects.append({
            "subject_code": code,
            "subject_name": c_meta.get("course_name") or row["subject_name"] or code,
            "lecturer_name": c_meta.get("faculty_name") or row["fac_name"],
            "classes_held": held,
            "total_present_marks": att_marks,
            "monthly_class_avg_pct": avg_pct
        })

    conn.close()
    return jsonify({"success": True, "month": month, "total_students": total_students, "subjects": subjects})

@app.route("/api/timetable/setup", methods=["POST"])
def setup_timetable():
    """Cleanly replaces or inserts real manual timetable, courses, and faculty entries."""
    if not ALLOW_DB_VIEW:
        return jsonify({"error": "Forbidden"}), 403
    data = request.get_json() or {}
    replace = bool(data.get("replace", False))
    courses_in = data.get("courses", [])
    periods_in = data.get("timetable", [])

    conn = get_db()
    cursor = conn.cursor()
    if replace:
        cursor.execute("DELETE FROM timetable")
        cursor.execute("DELETE FROM courses")

    for c in courses_in:
        code = c.get("course_code", "").strip().upper()
        name = c.get("course_name", "").strip()
        fac_name = c.get("faculty_name", "").strip()
        fac_id = c.get("faculty_id", "").strip() or f"FAC-{code}"
        room = c.get("room_no", "").strip()
        credits = int(c.get("credits", 4))
        if code and name:
            cursor.execute("""
            INSERT OR REPLACE INTO courses (course_code, course_name, faculty_name, faculty_id, room_no, credits)
            VALUES (?, ?, ?, ?, ?, ?)
            """, (code, name, fac_name, fac_id, room, credits))
            if fac_name:
                cursor.execute("""
                INSERT OR IGNORE INTO faculty (faculty_id, name, mobile, department, designation, subject, password_hash)
                VALUES (?, ?, '', 'Dept of Computer Science & Engineering', 'Lecturer', ?, ?)
                """, (fac_id, fac_name, f"{code} - {name}", hash_password("facultyPass2026")))

    for p in periods_in:
        cursor.execute("""
        INSERT INTO timetable (day_of_week, period_no, course_code, course_name, faculty_name, room_no, start_time, end_time, is_lab)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            p.get("day_of_week", "Mon")[:3].capitalize(),
            int(p.get("period_no", 1)),
            p.get("course_code", "").strip().upper(),
            p.get("course_name", "").strip(),
            p.get("faculty_name", "").strip(),
            p.get("room_no", "").strip(),
            p.get("start_time", "").strip(),
            p.get("end_time", "").strip(),
            1 if p.get("is_lab") else 0
        ))

    conn.commit()
    conn.close()
    return jsonify({"success": True, "courses_saved": len(courses_in), "periods_saved": len(periods_in)})

@app.route("/api/student/rebind-ticket", methods=["POST"])
def student_rebind_ticket():
    data = request.get_json() or {}
    identifier = (data.get("identifier") or data.get("usn") or data.get("email") or "").strip()
    password = data.get("password", "").strip()
    reason = data.get("reason", "Switched to new smartphone").strip() or "Switched to new smartphone"
    new_device_id = data.get("new_device_id", "").strip()

    if not identifier or not new_device_id:
        return jsonify({"success": False, "message": "USN/Email and new device fingerprint are required."}), 400

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT usn, name, email, password_hash, bound_device_id FROM students WHERE usn = ? OR LOWER(email) = ?",
        (identifier.upper(), normalize_email(identifier))
    )
    stu = cursor.fetchone()
    if not stu:
        conn.close()
        return jsonify({"success": False, "message": "Student account not found."}), 404

    auth = get_auth_user()
    same_logged_student = bool(auth and auth["role"] == "student" and auth["user"]["usn"] == stu["usn"])
    if not same_logged_student:
        if not password or stu["password_hash"] != hash_password(password):
            conn.close()
            return jsonify({"success": False, "message": "Valid student password is required to submit a Device Re-bind Ticket."}), 401

    if not TEST_MODE:
        cursor.execute("SELECT usn FROM students WHERE bound_device_id = ? AND usn != ?", (new_device_id, stu["usn"]))
        other = cursor.fetchone()
        if other:
            conn.close()
            return jsonify({"success": False, "message": f"Device {new_device_id} is already bound to USN {other['usn']}."}), 409

    cursor.execute("""
    INSERT INTO device_rebinding_tickets (usn, student_name, old_device_id, new_device_id, reason, status)
    VALUES (?, ?, ?, ?, ?, 'PENDING_HOD_APPROVAL')
    """, (stu["usn"], stu["name"], stu["bound_device_id"], new_device_id, reason))
    ticket_id = cursor.lastrowid
    conn.commit()
    conn.close()

    return jsonify({
        "success": True,
        "raw_ticket_id": ticket_id,
        "ticket_id": f"TKT-VSM-{ticket_id:04d}",
        "message": f"Device Re-binding Ticket #TKT-VSM-{ticket_id:04d} sent for Lecturer approval."
    }), 201

@app.route("/api/faculty/rebind-tickets", methods=["GET"])
def faculty_list_rebind_tickets():
    auth = get_auth_user()
    if not auth or auth["role"] != "faculty":
        return jsonify({"success": False, "message": "Faculty authentication required."}), 401
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT t.ticket_id, t.usn, t.student_name, s.email, t.old_device_id, t.new_device_id, t.reason, t.status, t.created_at
        FROM device_rebinding_tickets t
        LEFT JOIN students s ON t.usn = s.usn
        ORDER BY CASE WHEN t.status = 'PENDING_HOD_APPROVAL' THEN 0 ELSE 1 END, t.ticket_id DESC
    """)
    tickets = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return jsonify({"success": True, "tickets": tickets})

@app.route("/api/faculty/rebind-tickets/<int:ticket_id>/decide", methods=["POST"])
def faculty_decide_rebind_ticket(ticket_id):
    auth = get_auth_user()
    if not auth or auth["role"] != "faculty":
        return jsonify({"success": False, "message": "Faculty authentication required."}), 401
    data = request.get_json() or {}
    decision = (data.get("decision") or "").strip().lower()
    if decision not in {"approve", "reject"}:
        return jsonify({"success": False, "message": "Decision must be 'approve' or 'reject'."}), 400

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM device_rebinding_tickets WHERE ticket_id = ?", (ticket_id,))
    ticket = cursor.fetchone()
    if not ticket:
        conn.close()
        return jsonify({"success": False, "message": "Re-binding ticket not found."}), 404

    if decision == "approve":
        if not TEST_MODE:
            cursor.execute("SELECT usn FROM students WHERE bound_device_id = ? AND usn != ?", (ticket["new_device_id"], ticket["usn"]))
            conflict = cursor.fetchone()
            if conflict:
                conn.close()
                return jsonify({"success": False, "message": f"Cannot approve: {ticket['new_device_id']} is already bound to {conflict['usn']}."}), 409
        cursor.execute("UPDATE students SET bound_device_id = ? WHERE usn = ?", (ticket["new_device_id"], ticket["usn"]))
        cursor.execute("UPDATE device_rebinding_tickets SET status = 'APPROVED' WHERE ticket_id = ?", (ticket_id,))
        msg = f"Approved! USN {ticket['usn']} rebound to {ticket['new_device_id']}."
    else:
        cursor.execute("UPDATE device_rebinding_tickets SET status = 'REJECTED' WHERE ticket_id = ?", (ticket_id,))
        msg = f"Rejected re-binding ticket #TKT-VSM-{ticket_id:04d}."

    conn.commit()
    conn.close()
    return jsonify({"success": True, "status": "APPROVED" if decision == "approve" else "REJECTED", "message": msg})

@app.route("/api/session/simulate-checkin", methods=["POST"])
def simulate_checkin():
    if not TEST_MODE:
        return jsonify({"error": "Forbidden"}), 403
    data = request.get_json(silent=True) or {}
    requested_count = int(data.get("count", 1))

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM class_sessions WHERE is_active = 1 LIMIT 1")
    session = cursor.fetchone()
    if not session:
        conn.close()
        return jsonify({"success": False, "message": "No active session broadcast found."}), 400

    # Find registered students who haven't checked into this session yet
    cursor.execute("""
    SELECT s.* FROM students s
    WHERE s.usn NOT IN (
        SELECT r.usn FROM attendance_records r WHERE r.session_id = ?
    )
    ORDER BY s.usn ASC
    LIMIT ?
    """, (session["session_id"], max(1, requested_count)))
    candidates = cursor.fetchall()

    if not candidates:
        conn.close()
        return jsonify({"success": False, "message": "All registered students in this batch are already present!"}), 200

    timestamp = datetime.now().strftime("%Y-%m-%d %I:%M:%S %p")
    token = get_current_totp(session["secret_seed"])
    simulated_names = []

    for candidate in candidates:
        cursor.execute("""
        INSERT INTO attendance_records (session_id, usn, student_name, subject_code, timestamp, status, device_id, device_verified, acoustic_token)
        VALUES (?, ?, ?, ?, ?, 'PRESENT', ?, 1, ?)
        """, (session["session_id"], candidate["usn"], candidate["name"], session["subject_code"], timestamp, candidate["bound_device_id"], token))
        simulated_names.append(f"{candidate['name']} ({candidate['usn']})")

    conn.commit()
    conn.close()

    return jsonify({
        "success": True,
        "count": len(candidates),
        "simulated_students": simulated_names,
        "message": f"Successfully simulated ultrasonic attendance for {len(candidates)} student(s)!"
    })

@app.route("/api/export/vtu-sheet", methods=["GET"])
def export_vtu_sheet():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM class_sessions WHERE is_active = 1 LIMIT 1")
    session = cursor.fetchone()
    if not session:
        cursor.execute("SELECT * FROM class_sessions ORDER BY created_at DESC LIMIT 1")
        session = cursor.fetchone()

    session_id = session["session_id"] if session else "SES-PENDING"
    subject_code = session["subject_code"] if session else "CSE"
    subject_name = session["subject_name"] if session else "Attendance Session"
    room_no = session["room_no"] if session else "Classroom 1"
    freq_khz = session["frequency_khz"] if session else 17.5
    secret_seed = session["secret_seed"] if session else "LIVE"

    fac_name = "Course Instructor"
    if session and session["faculty_id"]:
        cursor.execute("SELECT name FROM faculty WHERE faculty_id = ?", (session["faculty_id"],))
        fac_row = cursor.fetchone()
        if fac_row and fac_row["name"]:
            fac_name = fac_row["name"]

    records = []
    if session:
        cursor.execute("""
        SELECT * FROM attendance_records 
        WHERE session_id = ?
        ORDER BY timestamp ASC
        """, (session["session_id"],))
        records = cursor.fetchall()

    cursor.execute("SELECT COUNT(*) as total FROM students")
    total_students = cursor.fetchone()["total"]
    conn.close()

    present_count = len(records)
    quorum_pct = round((present_count / max(1, total_students)) * 100, 1)

    table_rows = ""
    for idx, r in enumerate(records, 1):
        ts = r["timestamp"].split(" ")[1] if " " in r["timestamp"] else r["timestamp"]
        table_rows += f"""<tr>
          <td class="text-center">{idx}</td>
          <td><strong>{r['usn']}</strong></td>
          <td>{r['student_name']}</td>
          <td>{ts}</td>
          <td><code>{r['device_id']}</code></td>
          <td class="text-center font-mono">#{r['acoustic_token']}</td>
          <td class="text-center verified-badge">&#x2713; Verified Ultrasonic</td>
        </tr>"""

    template = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>VTU Official Attendance Audit Sheet - __CODE__</title>
  <style>
    @page { size: A4 portrait; margin: 15mm; }
    body { font-family: 'Times New Roman', serif; color: #111; margin: 0; padding: 24px; line-height: 1.4; background: #fff; }
    .header { text-align: center; border-bottom: 2.5px solid #222; padding-bottom: 12px; margin-bottom: 16px; }
    .vtu-title { font-size: 15pt; font-weight: bold; letter-spacing: 0.5px; margin: 0; color: #111; }
    .inst-title { font-size: 13pt; font-weight: bold; margin: 4px 0; color: #1e1b4b; }
    .dept-title { font-size: 11pt; font-weight: bold; margin: 2px 0; color: #334155; }
    .audit-seal { display: inline-block; border: 1.5px solid #00a572; color: #00875a; padding: 3px 12px; border-radius: 4px; font-size: 9pt; font-weight: bold; margin-top: 6px; }
    .meta-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; font-size: 10pt; margin-bottom: 16px; padding: 10px 14px; background: #f8fafc; border: 1px solid #cbd5e1; }
    table { width: 100%; border-collapse: collapse; font-size: 10pt; margin-top: 10px; }
    th, td { border: 1px solid #475569; padding: 7px 10px; text-align: left; }
    th { background-color: #f1f5f9; font-weight: bold; color: #0f172a; }
    .text-center { text-align: center; }
    .text-right { text-align: right; }
    .verified-badge { color: #047857; font-weight: bold; }
    .footer-signatures { margin-top: 60px; display: grid; grid-template-columns: 1fr 1fr 1fr; text-align: center; font-size: 10pt; font-weight: bold; }
    .sig-line { border-top: 1px dashed #333; margin-top: 45px; padding-top: 6px; }
    .print-bar { position: fixed; top: 12px; right: 12px; background: #1e1b4b; color: white; padding: 10px 18px; border-radius: 8px; font-family: sans-serif; font-size: 12px; font-weight: bold; cursor: pointer; border: none; box-shadow: 0 4px 14px rgba(0,0,0,0.3); transition: all 0.2s; }
    .print-bar:hover { background: #312e81; transform: scale(1.02); }
    @media print { .print-bar { display: none; } body { padding: 0; } }
  </style>
</head>
<body>
  <button class="print-bar" onclick="window.print()">Print / Save as PDF</button>

  <div class="header">
    <h1 class="vtu-title">VISVESVARAYA TECHNOLOGICAL UNIVERSITY, BELAGAVI</h1>
    <h2 class="inst-title">VSM'S S. R. KITTOOR INSTITUTE OF TECHNOLOGY, NIPANI</h2>
    <h3 class="dept-title">DEPARTMENT OF COMPUTER SCIENCE & ENGINEERING</h3>
    <div class="audit-seal">PROXIMA-PROOF ULTRASONIC FSK ACOUSTIC ATTENDANCE AUDIT SHEET</div>
  </div>

  <div class="meta-grid">
    <div><strong>Course:</strong> __CODE__ - __NAME__</div>
    <div><strong>Academic Term:</strong> 5th Semester B.E. (Odd Sem 2024-25)</div>
    <div><strong>Classroom / Venue:</strong> __ROOM__ (Lectern Podium 01)</div>
    <div><strong>Carrier Frequency:</strong> __FREQ__ kHz (Inaudible FSK Beacon)</div>
    <div><strong>Course Instructor:</strong> __FACULTY__</div>
    <div><strong>Audit Session ID:</strong> __SESSION_ID__</div>
    <div><strong>Quorum Ratio:</strong> __PRESENT__ / __TOTAL__ Students Present (__QUORUM__%)</div>
    <div><strong>Audit Timestamp:</strong> __DATE__</div>
  </div>

  <table>
    <thead>
      <tr>
        <th class="text-center" style="width: 35px;">Sl.</th>
        <th>University Seat No. (USN)</th>
        <th>Student Full Name</th>
        <th>Time Verified</th>
        <th>Bound Hardware Signature</th>
        <th class="text-center">Acoustic Token</th>
        <th class="text-center">Verification Status</th>
      </tr>
    </thead>
    <tbody>
      __ROWS__
    </tbody>
  </table>

  <div class="footer-signatures">
    <div>
      <div class="sig-line">Signature of Course Instructor</div>
      <div>__FACULTY__</div>
    </div>
    <div>
      <div class="sig-line">Signature of Class Coordinator</div>
      <div>Dept of CSE</div>
    </div>
    <div>
      <div class="sig-line">Signature of Head of Department</div>
      <div>HOD, Computer Science & Engg</div>
    </div>
  </div>

  <div style="margin-top: 35px; font-size: 8pt; color: #64748b; text-align: center; border-top: 1px solid #cbd5e1; padding-top: 8px;">
    SonicAttend Cryptographic Signature: SHA256-FSK-__SEED__ • Visvesvaraya Technological University Compliant
  </div>
</body>
</html>"""

    html = (template
        .replace("__CODE__", str(subject_code))
        .replace("__NAME__", str(subject_name))
        .replace("__ROOM__", str(room_no))
        .replace("__FREQ__", str(freq_khz))
        .replace("__SESSION_ID__", str(session_id))
        .replace("__PRESENT__", str(present_count))
        .replace("__TOTAL__", str(total_students))
        .replace("__QUORUM__", str(quorum_pct))
        .replace("__DATE__", datetime.now().strftime("%d-%b-%Y %I:%M %p"))
        .replace("__ROWS__", table_rows)
        .replace("__FACULTY__", str(fac_name))
        .replace("__SEED__", str(secret_seed))
    )

    return html

if __name__ == "__main__":
    print("=" * 70)
    print(" SONICATTEND BACKEND ENGINE - VSMSRKITE NIPANI")
    print(" Proxy-Proof Inaudible Acoustic Attendance Platform")
    print(" Server Running at: http://127.0.0.1:5000")
    print("=" * 70)
    app.run(host="0.0.0.0", port=5000, debug=True)

