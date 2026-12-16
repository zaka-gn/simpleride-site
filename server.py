#!/usr/bin/env python3
"""SimpleRide MVP backend.

Safe defaults: demo mode is OFF. With no SMS provider, sign-in returns 503.
Set DEMO_MODE=1 only for a private local/demo preview; its one-time code is
random and returned to that demo browser only. Card payments are never charged.
"""
from __future__ import annotations
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("SIMPLERIDE_DB_PATH", str(ROOT.parent / "simpleride-demo.sqlite3"))).resolve()
PORT = int(os.environ.get("PORT", "4173"))
BIND_HOST = os.environ.get("BIND_HOST", "127.0.0.1")
DEMO_MODE = os.environ.get("DEMO_MODE", "0") == "1"
OTP_PEPPER = os.environ.get("OTP_PEPPER", "local-demo-only-change-me")
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "").rstrip("/")
CITIES = ["Agadir", "Casablanca", "Rabat", "Marrakech", "Tangier", "Fes", "Meknes", "Oujda", "Tetouan", "Kenitra", "Safi", "El Jadida"]
RATE_BUCKETS: dict[str, list[float]] = {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def otp_hash(phone: str, code: str) -> str:
    return hmac.new(OTP_PEPPER.encode(), f"{phone}:{code}".encode(), hashlib.sha256).hexdigest()


def normalize_phone(raw: str) -> str | None:
    value = str(raw or "").strip()
    digits = re.sub(r"\D", "", value)
    if digits.startswith("00212"):
        digits = digits[2:]
    if digits.startswith("0") and len(digits) == 10:
        digits = "212" + digits[1:]
    elif digits.startswith(("6", "7", "5")) and len(digits) == 9:
        digits = "212" + digits
    if not re.fullmatch(r"212[567]\d{8}", digits):
        return None
    return "+" + digits


def rate_allowed(key: str, max_count: int, window_sec: int) -> bool:
    now = time.time()
    old = [t for t in RATE_BUCKETS.get(key, []) if now - t < window_sec]
    if len(old) >= max_count:
        RATE_BUCKETS[key] = old
        return False
    old.append(now)
    RATE_BUCKETS[key] = old
    if len(RATE_BUCKETS) > 10000:
        for k in list(RATE_BUCKETS)[:2000]:
            if not RATE_BUCKETS[k] or now - RATE_BUCKETS[k][-1] > 3600:
                RATE_BUCKETS.pop(k, None)
    return True


def int_field(value, name, minimum, maximum):
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be an integer")
    if number < minimum or number > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return number


def safe_coord(value, name, low, high):
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be numeric")
    if not (low <= number <= high):
        raise ValueError(f"{name} is outside the valid range")
    return number


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          phone TEXT NOT NULL UNIQUE,
          role TEXT NOT NULL CHECK(role IN ('rider','driver')),
          city TEXT NOT NULL DEFAULT 'Agadir',
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
          token TEXT PRIMARY KEY,
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rides (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          rider_id INTEGER NOT NULL REFERENCES users(id),
          driver_id INTEGER REFERENCES users(id),
          city TEXT NOT NULL,
          pickup TEXT NOT NULL,
          destination TEXT NOT NULL,
          pickup_lat REAL,
          pickup_lon REAL,
          destination_lat REAL,
          destination_lon REAL,
          vehicle TEXT NOT NULL,
          proposed_fare INTEGER NOT NULL,
          agreed_fare INTEGER,
          payment_method TEXT NOT NULL CHECK(payment_method IN ('cash','card')),
          payment_status TEXT NOT NULL DEFAULT 'not_started',
          status TEXT NOT NULL DEFAULT 'searching',
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS offers (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          ride_id INTEGER NOT NULL REFERENCES rides(id) ON DELETE CASCADE,
          driver_id INTEGER NOT NULL REFERENCES users(id),
          amount INTEGER NOT NULL,
          eta_minutes INTEGER NOT NULL DEFAULT 5,
          note TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL DEFAULT 'pending',
          created_at TEXT NOT NULL,
          UNIQUE(ride_id, driver_id)
        );
        CREATE TABLE IF NOT EXISTS payment_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          ride_id INTEGER NOT NULL REFERENCES rides(id) ON DELETE CASCADE,
          method TEXT NOT NULL,
          status TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS otps (
          phone TEXT PRIMARY KEY,
          code_hash TEXT NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0,
          expires_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_rides_city_status_created ON rides(city,status,created_at);
        CREATE INDEX IF NOT EXISTS idx_rides_rider_created ON rides(rider_id,created_at);
        CREATE INDEX IF NOT EXISTS idx_offers_ride ON offers(ride_id,status);
        CREATE INDEX IF NOT EXISTS idx_sessions_expiry ON sessions(expires_at);
        """)
        # OTPs are ephemeral: discard legacy plaintext codes during upgrade.
        cols = {r[1] for r in c.execute("PRAGMA table_info(otps)").fetchall()}
        if "code_hash" not in cols:
            c.execute("DROP TABLE otps")
            c.execute("CREATE TABLE otps(phone TEXT PRIMARY KEY,code_hash TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,expires_at INTEGER NOT NULL)")
        # Migrate old raw bearer tokens to one-way hashes at rest.
        for row in c.execute("SELECT token FROM sessions").fetchall():
            old = row["token"]
            if not re.fullmatch(r"[0-9a-f]{64}", old or ""):
                c.execute("UPDATE sessions SET token=? WHERE token=?", (token_hash(old), old))
        c.execute("DELETE FROM sessions WHERE expires_at<=?", (int(time.time()),))
        c.execute("DELETE FROM otps WHERE expires_at<=?", (int(time.time()),))


def public_user(row):
    if row is None:
        return None
    return {"id": row["id"], "role": row["role"], "city": row["city"], "phone": row["phone"]}


class Handler(SimpleHTTPRequestHandler):
    server_version = "SimpleRide"
    sys_version = ""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, fmt, *args):
        print("[SimpleRide] " + fmt % args)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Permissions-Policy", "geolocation=(self), camera=(), microphone=()")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline' https://unpkg.com; style-src 'self' 'unsafe-inline' https://unpkg.com; img-src 'self' data: blob: https://*.tile.openstreetmap.org; connect-src 'self' https://*.tile.openstreetmap.org; font-src 'self' data:; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'")
        origin = self.headers.get("Origin", "").rstrip("/")
        if ALLOWED_ORIGIN and origin == ALLOWED_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")
        if self.headers.get("X-Forwarded-Proto", "") == "https":
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        super().end_headers()

    def translate_path(self, path):
        # Serve only the public app shell and image assets; never expose source, DB, dotfiles or README.
        clean = unquote(urlparse(path).path)
        if clean in ("/", "/index.html"):
            return str(ROOT / "index.html")
        if clean in ("/privacy.html", "/terms.html", "/contact.html"):
            return str(ROOT / clean.lstrip("/"))
        if clean.startswith("/assets/") and ".." not in Path(clean).parts:
            candidate = (ROOT / clean.lstrip("/")).resolve()
            if ROOT.resolve() in candidate.parents and candidate.is_file():
                return str(candidate)
        return str(ROOT / "__not_public__")

    def send_json(self, status, payload, extra_headers=None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 50_000:
                raise ValueError("Request too large")
            result = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(result, dict):
                raise ValueError("JSON object required")
            return result
        except Exception as exc:
            raise ValueError("Invalid JSON request") from exc

    def route(self):
        return urlparse(self.path).path.rstrip("/") or "/"

    def client_key(self):
        return self.client_address[0]

    def cookie_token(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            return cookie["sr_session"].value if "sr_session" in cookie else ""
        except Exception:
            return ""

    def auth_user(self):
        raw = self.cookie_token()
        if not raw:
            return None
        hashed = token_hash(raw)
        with db() as c:
            row = c.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.expires_at>?", (hashed, int(time.time()))).fetchone()
        return public_user(row)

    def require_user(self):
        user = self.auth_user()
        if not user:
            self.send_json(401, {"error": "Sign-in required"})
            return None
        return user

    def origin_allowed(self):
        origin = self.headers.get("Origin", "").rstrip("/")
        if not origin:
            return True
        if ALLOWED_ORIGIN:
            return origin == ALLOWED_ORIGIN
        parsed = urlparse(origin)
        forwarded = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
            return False
        if parsed.netloc.lower() != self.headers.get("Host", "").lower():
            return False
        return not forwarded or (forwarded in ("http", "https") and parsed.scheme == forwarded)

    def do_OPTIONS(self):
        origin = self.headers.get("Origin", "").rstrip("/")
        if ALLOWED_ORIGIN and origin == ALLOWED_ORIGIN:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.send_header("Vary", "Origin")
            self.end_headers()
        else:
            self.send_json(403, {"error": "Origin not allowed"})

    def do_GET(self):
        path = self.route()
        if path == "/api/health":
            return self.send_json(200, {"ok": True, "mode": "demo" if DEMO_MODE else "unconfigured", "sms_live": False, "card_live": False})
        if path == "/api/cities":
            return self.send_json(200, {"cities": CITIES})
        if path == "/api/me":
            user = self.require_user()
            if user:
                self.send_json(200, {"user": user})
            return
        if path == "/api/rides":
            user = self.require_user()
            if not user:
                return
            query = parse_qs(urlparse(self.path).query)
            try:
                limit = int_field(query.get("limit", ["30"])[0], "limit", 1, 50)
                offset = int_field(query.get("offset", ["0"])[0], "offset", 0, 100000)
            except ValueError as exc:
                return self.send_json(400, {"error": str(exc)})
            with db() as c:
                view = query.get("view", [""])[0]
                if user["role"] == "driver" and view == "open":
                    rows = c.execute("SELECT r.* FROM rides r WHERE r.city=? AND r.status IN ('searching','offered') AND r.rider_id<>? ORDER BY r.created_at DESC LIMIT ? OFFSET ?", (user["city"], user["id"], limit, offset)).fetchall()
                elif user["role"] == "driver":
                    rows = c.execute("SELECT r.* FROM rides r WHERE r.driver_id=? OR r.id IN (SELECT ride_id FROM offers WHERE driver_id=?) ORDER BY r.created_at DESC LIMIT ? OFFSET ?", (user["id"], user["id"], limit, offset)).fetchall()
                else:
                    rows = c.execute("SELECT * FROM rides WHERE rider_id=? ORDER BY created_at DESC LIMIT ? OFFSET ?", (user["id"], limit, offset)).fetchall()
                rides = [dict(r) for r in rows]
                for ride in rides:
                    # Never expose contact details or internal driver IDs in public offer lists.
                    ride["offers"] = [dict(o) for o in c.execute("SELECT id,ride_id,amount,eta_minutes,note,status,created_at FROM offers WHERE ride_id=? ORDER BY created_at", (ride["id"],)).fetchall()]
            return self.send_json(200, {"rides": rides, "limit": limit, "offset": offset})
        if path.startswith("/api/rides/"):
            user = self.require_user()
            if not user:
                return
            parts = path.split("/")
            try:
                ride_id = int(parts[3])
            except (ValueError, IndexError):
                return self.send_json(404, {"error": "Ride not found"})
            with db() as c:
                ride = c.execute("SELECT * FROM rides WHERE id=?", (ride_id,)).fetchone()
                if not ride:
                    return self.send_json(404, {"error": "Ride not found"})
                if user["role"] == "rider" and ride["rider_id"] != user["id"]:
                    return self.send_json(404, {"error": "Ride not found"})
                if user["role"] == "driver" and (ride["city"] != user["city"] or (ride["driver_id"] != user["id"] and ride["status"] not in ("searching", "offered") and not c.execute("SELECT 1 FROM offers WHERE ride_id=? AND driver_id=?", (ride_id, user["id"])).fetchone())):
                    return self.send_json(404, {"error": "Ride not found"})
                result = dict(ride)
                result["offers"] = [dict(o) for o in c.execute("SELECT id,ride_id,amount,eta_minutes,note,status,created_at FROM offers WHERE ride_id=? ORDER BY created_at", (ride_id,)).fetchall()]
            return self.send_json(200, {"ride": result})
        return super().do_GET()

    def do_POST(self):
        path = self.route()
        if not self.origin_allowed():
            return self.send_json(403, {"error": "Origin not allowed"})
        try:
            body = self.read_json()
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})
        ip = self.client_key()

        if path == "/api/auth/request-otp":
            if not rate_allowed(f"otp-ip:{ip}", 10, 3600):
                return self.send_json(429, {"error": "Too many code requests. Try again later."})
            phone = normalize_phone(body.get("phone", ""))
            city = str(body.get("city", "Agadir"))
            if not phone:
                return self.send_json(400, {"error": "Enter a valid Moroccan mobile number"})
            if city not in CITIES:
                return self.send_json(400, {"error": "Choose a supported city"})
            if not rate_allowed(f"otp-phone:{phone}", 4, 3600):
                return self.send_json(429, {"error": "Too many code requests for this number"})
            if not DEMO_MODE:
                return self.send_json(503, {"error": "Live SMS is not configured; sign-in is disabled."})
            code = f"{secrets.randbelow(900000)+100000}"
            with db() as c:
                c.execute("INSERT INTO otps(phone,code_hash,attempts,expires_at) VALUES(?,?,0,?) ON CONFLICT(phone) DO UPDATE SET code_hash=excluded.code_hash,attempts=0,expires_at=excluded.expires_at", (phone, otp_hash(phone, code), int(time.time())+300))
            return self.send_json(200, {"ok": True, "message": "Private demo OTP created", "demo_code": code})

        if path == "/api/auth/verify-otp":
            if not rate_allowed(f"otp-verify-ip:{ip}", 20, 900):
                return self.send_json(429, {"error": "Too many attempts. Try again later."})
            phone = normalize_phone(body.get("phone", ""))
            code = str(body.get("code", ""))
            role = str(body.get("role", "rider"))
            city = str(body.get("city", "Agadir"))
            if not phone or not re.fullmatch(r"\d{6}", code):
                return self.send_json(400, {"error": "Enter a valid phone number and six-digit code"})
            if role not in ("rider", "driver") or city not in CITIES:
                return self.send_json(400, {"error": "Invalid role or city"})
            if not DEMO_MODE:
                return self.send_json(503, {"error": "Live SMS is not configured; sign-in is disabled."})
            if not rate_allowed(f"otp-verify-phone:{phone}", 8, 900):
                return self.send_json(429, {"error": "Too many attempts for this number"})
            raw_token = secrets.token_urlsafe(32)
            with db() as c:
                c.execute("BEGIN IMMEDIATE")
                otp = c.execute("SELECT * FROM otps WHERE phone=? AND expires_at>?", (phone, int(time.time()))).fetchone()
                if not otp:
                    return self.send_json(401, {"error": "Incorrect or expired code"})
                if not hmac.compare_digest(otp["code_hash"], otp_hash(phone, code)):
                    attempts = otp["attempts"]+1
                    if attempts >= 5:
                        c.execute("DELETE FROM otps WHERE phone=?", (phone,))
                    else:
                        c.execute("UPDATE otps SET attempts=? WHERE phone=?", (attempts, phone))
                    return self.send_json(401, {"error": "Incorrect or expired code"})
                existing = c.execute("SELECT * FROM users WHERE phone=?", (phone,)).fetchone()
                if existing and existing["role"] != role:
                    return self.send_json(409, {"error": "This phone is already registered for another account type. Use separate numbers."})
                if existing:
                    active = c.execute("SELECT 1 FROM rides WHERE (rider_id=? OR driver_id=?) AND status IN ('accepted','driver_arriving','on_trip') LIMIT 1", (existing["id"], existing["id"])).fetchone()
                    if active and existing["city"] != city:
                        return self.send_json(409, {"error": "Finish active rides before changing your city."})
                    c.execute("UPDATE users SET city=? WHERE id=?", (city, existing["id"]))
                    user = c.execute("SELECT * FROM users WHERE id=?", (existing["id"],)).fetchone()
                else:
                    c.execute("INSERT INTO users(phone,role,city,created_at) VALUES(?,?,?,?)", (phone, role, city, now_iso()))
                    user = c.execute("SELECT * FROM users WHERE phone=?", (phone,)).fetchone()
                c.execute("DELETE FROM otps WHERE phone=?", (phone,))
                c.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES(?,?,?)", (token_hash(raw_token), user["id"], int(time.time())+60*60*24*7))
            cross_site = bool(ALLOWED_ORIGIN)
            cookie = f"sr_session={raw_token}; HttpOnly; Path=/; SameSite={'None' if cross_site else 'Lax'}; Max-Age={60*60*24*7}"
            if cross_site or self.headers.get("X-Forwarded-Proto", "") == "https" or self.headers.get("Origin", "").startswith("https://"):
                cookie += "; Secure"
            return self.send_json(200, {"user": public_user(user), "demo": True}, {"Set-Cookie": cookie})

        if path == "/api/auth/logout":
            raw = self.cookie_token()
            if raw:
                with db() as c:
                    c.execute("DELETE FROM sessions WHERE token=?", (token_hash(raw),))
            clear_cookie = f"sr_session=; HttpOnly; Path=/; SameSite={'None' if ALLOWED_ORIGIN else 'Lax'}; Max-Age=0" + ("; Secure" if ALLOWED_ORIGIN or self.headers.get("X-Forwarded-Proto", "") == "https" else "")
            return self.send_json(200, {"ok": True}, {"Set-Cookie": clear_cookie})

        if path == "/api/rides":
            user = self.require_user()
            if not user:
                return
            if user["role"] != "rider":
                return self.send_json(403, {"error": "Switch to a rider account to request a ride"})
            if not rate_allowed(f"ride-user:{user['id']}", 10, 3600):
                return self.send_json(429, {"error": "Ride request limit reached. Try again later."})
            city = str(body.get("city", user["city"]))
            pickup = str(body.get("pickup", "")).strip()[:180]
            destination = str(body.get("destination", "")).strip()[:180]
            vehicle = str(body.get("vehicle", "car"))
            payment = str(body.get("payment_method", "cash"))
            try:
                fare = int_field(body.get("proposed_fare", 0), "fare", 10, 5000)
                coords = [safe_coord(body.get("pickup_lat"), "pickup_lat", -90, 90), safe_coord(body.get("pickup_lon"), "pickup_lon", -180, 180), safe_coord(body.get("destination_lat"), "destination_lat", -90, 90), safe_coord(body.get("destination_lon"), "destination_lon", -180, 180)]
                if (coords[0] is None) != (coords[1] is None) or (coords[2] is None) != (coords[3] is None):
                    raise ValueError("Coordinates must be supplied as latitude/longitude pairs")
            except ValueError as exc:
                return self.send_json(400, {"error": str(exc)})
            if city not in CITIES or not pickup or not destination or pickup.casefold() == destination.casefold():
                return self.send_json(400, {"error": "Check city, pickup and destination"})
            if vehicle not in ("car", "taxi", "moto") or payment not in ("cash", "card"):
                return self.send_json(400, {"error": "Invalid vehicle or payment method"})
            if payment == "card" and not DEMO_MODE:
                return self.send_json(503, {"error": "Card payments are not configured; choose cash for this pilot."})
            with db() as c:
                cur = c.execute("INSERT INTO rides(rider_id,city,pickup,destination,pickup_lat,pickup_lon,destination_lat,destination_lon,vehicle,proposed_fare,payment_method,payment_status,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (user["id"], city, pickup, destination, *coords, vehicle, fare, payment, "test_pending" if payment == "card" else "cash_due", "searching", now_iso(), now_iso()))
                ride_id = cur.lastrowid
                c.execute("INSERT INTO payment_events(ride_id,method,status,created_at) VALUES(?,?,?,?)", (ride_id, payment, "test_pending" if payment == "card" else "cash_due", now_iso()))
                ride = c.execute("SELECT * FROM rides WHERE id=?", (ride_id,)).fetchone()
            return self.send_json(201, {"ride": dict(ride), "notice": "Card payment is test-only; no real charge was made." if payment == "card" else "Cash due to driver after the trip."})

        if path.startswith("/api/rides/"):
            user = self.require_user()
            if not user:
                return
            parts = path.split("/")
            try:
                ride_id = int(parts[3])
            except (ValueError, IndexError):
                return self.send_json(404, {"error": "Ride not found"})
            action = parts[4] if len(parts) > 4 else ""
            if action == "offers":
                if user["role"] != "driver" or not rate_allowed(f"offer-user:{user['id']}", 30, 60):
                    return self.send_json(403 if user["role"] != "driver" else 429, {"error": "Driver offer not allowed or rate limited"})
                try:
                    amount = int_field(body.get("amount", 0), "offer", 10, 5000)
                    eta = int_field(body.get("eta_minutes", 5), "ETA", 1, 180)
                except ValueError as exc:
                    return self.send_json(400, {"error": str(exc)})
                note = str(body.get("note", ""))[:200]
                with db() as c:
                    c.execute("BEGIN IMMEDIATE")
                    ride = c.execute("SELECT * FROM rides WHERE id=?", (ride_id,)).fetchone()
                    if not ride or ride["city"] != user["city"]:
                        return self.send_json(404, {"error": "Ride not found in your city"})
                    if ride["rider_id"] == user["id"] or ride["status"] not in ("searching", "offered"):
                        return self.send_json(409, {"error": "This ride is no longer accepting offers"})
                    c.execute("INSERT INTO offers(ride_id,driver_id,amount,eta_minutes,note,status,created_at) VALUES(?,?,?,?,?,'pending',?) ON CONFLICT(ride_id,driver_id) DO UPDATE SET amount=excluded.amount,eta_minutes=excluded.eta_minutes,note=excluded.note,status='pending',created_at=excluded.created_at", (ride_id, user["id"], amount, eta, note, now_iso()))
                    c.execute("UPDATE rides SET status='offered',updated_at=? WHERE id=? AND status IN ('searching','offered')", (now_iso(), ride_id))
                    offer = c.execute("SELECT id,ride_id,amount,eta_minutes,note,status,created_at FROM offers WHERE ride_id=? AND driver_id=?", (ride_id, user["id"])).fetchone()
                return self.send_json(201, {"offer": dict(offer)})
            if action == "accept":
                if user["role"] != "rider":
                    return self.send_json(403, {"error": "Only the rider can accept an offer"})
                try:
                    offer_id = int_field(body.get("offer_id", 0), "offer_id", 1, 2**31-1)
                except ValueError as exc:
                    return self.send_json(400, {"error": str(exc)})
                with db() as c:
                    c.execute("BEGIN IMMEDIATE")
                    ride = c.execute("SELECT * FROM rides WHERE id=? AND rider_id=?", (ride_id, user["id"])).fetchone()
                    if not ride or ride["status"] not in ("searching", "offered"):
                        return self.send_json(409, {"error": "Ride is no longer accepting offers"})
                    offer = c.execute("SELECT * FROM offers WHERE id=? AND ride_id=? AND status='pending'", (offer_id, ride_id)).fetchone()
                    if not offer:
                        return self.send_json(404, {"error": "Offer not found or expired"})
                    changed = c.execute("UPDATE rides SET driver_id=?,agreed_fare=?,status='accepted',updated_at=? WHERE id=? AND status IN ('searching','offered')", (offer["driver_id"], offer["amount"], now_iso(), ride_id)).rowcount
                    if not changed:
                        return self.send_json(409, {"error": "Ride was already updated"})
                    c.execute("UPDATE offers SET status=CASE WHEN id=? THEN 'accepted' ELSE 'declined' END WHERE ride_id=? AND status='pending'", (offer_id, ride_id))
                return self.send_json(200, {"ok": True, "status": "accepted", "agreed_fare": offer["amount"]})
            if action == "status":
                new_status = str(body.get("status", ""))
                with db() as c:
                    c.execute("BEGIN IMMEDIATE")
                    ride = c.execute("SELECT * FROM rides WHERE id=? AND driver_id=?", (ride_id, user["id"])).fetchone()
                    if user["role"] != "driver" or not ride:
                        return self.send_json(403, {"error": "Only the assigned driver can update this ride"})
                    allowed = {"accepted": "driver_arriving", "driver_arriving": "on_trip", "on_trip": "completed"}
                    if allowed.get(ride["status"]) != new_status:
                        return self.send_json(409, {"error": "Invalid ride status transition"})
                    changed = c.execute("UPDATE rides SET status=?,updated_at=? WHERE id=? AND status=?", (new_status, now_iso(), ride_id, ride["status"])).rowcount
                    if not changed:
                        return self.send_json(409, {"error": "Ride status changed; refresh and retry"})
                    if new_status == "completed" and ride["payment_method"] == "card":
                        c.execute("UPDATE rides SET payment_status='test_succeeded' WHERE id=?", (ride_id,))
                        c.execute("INSERT INTO payment_events(ride_id,method,status,created_at) VALUES(?,?,?,?)", (ride_id, "card", "test_succeeded_no_charge", now_iso()))
                return self.send_json(200, {"ok": True, "status": new_status})
            if action == "cancel":
                with db() as c:
                    c.execute("BEGIN IMMEDIATE")
                    changed = c.execute("UPDATE rides SET status='cancelled',updated_at=? WHERE id=? AND rider_id=? AND status IN ('searching','offered')", (now_iso(), ride_id, user["id"])).rowcount
                    if not changed:
                        return self.send_json(409, {"error": "Ride cannot be cancelled now"})
                    c.execute("UPDATE offers SET status='cancelled' WHERE ride_id=? AND status='pending'", (ride_id,))
                return self.send_json(200, {"ok": True, "status": "cancelled"})
            return self.send_json(404, {"error": "Unknown ride action"})
        return self.send_json(404, {"error": "API route not found"})


def main():
    init_db()
    server = ThreadingHTTPServer((BIND_HOST, PORT), Handler)
    print(f"SimpleRide server on {BIND_HOST}:{PORT} (DEMO_MODE={DEMO_MODE})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

if __name__ == "__main__":
    main()
