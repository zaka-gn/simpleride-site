#!/usr/bin/env python3
"""SimpleRide local MVP server (development/demo mode).

This is a functional prototype backend, not a production payment/SMS deployment.
Live SMS and card processing require contracted providers and server-side secrets.
"""
from __future__ import annotations
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT.parent / "simpleride-demo.sqlite3"
PORT = int(os.environ.get("PORT", "4173"))
DEMO_MODE = os.environ.get("DEMO_MODE", "1") == "1"
CITIES = ["Agadir", "Casablanca", "Rabat", "Marrakech", "Tangier", "Fes", "Meknes", "Oujda", "Tetouan", "Kenitra", "Safi", "El Jadida"]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          phone TEXT NOT NULL UNIQUE,
          role TEXT NOT NULL CHECK(role IN ('rider','driver')),
          city TEXT NOT NULL DEFAULT 'Agadir',
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS otps (
          phone TEXT PRIMARY KEY,
          code TEXT NOT NULL,
          expires_at INTEGER NOT NULL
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
        """)


def json_safe(row):
    return dict(row) if row is not None else None


class Handler(SimpleHTTPRequestHandler):
    server_version = "SimpleRideDemo/0.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, fmt, *args):
        print("[SimpleRide] " + fmt % args)

    def send_json(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 100_000:
                raise ValueError("Request too large")
            return json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            raise ValueError("Invalid JSON request")

    def route(self):
        return urlparse(self.path).path.rstrip("/") or "/"

    def auth_user(self):
        header = self.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            return None
        with db() as c:
            row = c.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.expires_at>?", (token, int(time.time()))).fetchone()
        return json_safe(row)

    def require_user(self):
        user = self.auth_user()
        if not user:
            self.send_json(401, {"error": "Sign-in required"})
            return None
        return user

    def do_GET(self):
        path = self.route()
        if path == "/api/health":
            return self.send_json(200, {"ok": True, "mode": "demo" if DEMO_MODE else "production", "service": "SimpleRide API"})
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
            with db() as c:
                if user["role"] == "driver" and query.get("view", [""])[0] == "open":
                    rows = c.execute("SELECT r.*,u.phone AS rider_phone FROM rides r JOIN users u ON u.id=r.rider_id WHERE r.city=? AND r.status IN ('searching','offered') ORDER BY r.created_at DESC", (user["city"],)).fetchall()
                elif user["role"] == "driver":
                    rows = c.execute("SELECT r.*,u.phone AS rider_phone FROM rides r JOIN users u ON u.id=r.rider_id WHERE r.driver_id=? OR r.id IN (SELECT ride_id FROM offers WHERE driver_id=?) ORDER BY r.created_at DESC", (user["id"], user["id"])).fetchall()
                else:
                    rows = c.execute("SELECT * FROM rides WHERE rider_id=? ORDER BY created_at DESC", (user["id"],)).fetchall()
                rides = [json_safe(r) for r in rows]
                for ride in rides:
                    ride["offers"] = [json_safe(o) for o in c.execute("SELECT o.*,u.phone AS driver_phone FROM offers o JOIN users u ON u.id=o.driver_id WHERE o.ride_id=? ORDER BY o.created_at", (ride["id"],)).fetchall()]
            return self.send_json(200, {"rides": rides})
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
                    return self.send_json(403, {"error": "Not your ride"})
                if user["role"] == "driver" and ride["driver_id"] not in (None, user["id"]):
                    return self.send_json(403, {"error": "Ride belongs to another driver"})
                result = json_safe(ride)
                result["offers"] = [json_safe(o) for o in c.execute("SELECT o.*,u.phone AS driver_phone FROM offers o JOIN users u ON u.id=o.driver_id WHERE o.ride_id=? ORDER BY o.created_at", (ride_id,)).fetchall()]
            return self.send_json(200, {"ride": result})
        return super().do_GET()

    def do_POST(self):
        path = self.route()
        try:
            body = self.read_json()
        except ValueError as e:
            return self.send_json(400, {"error": str(e)})

        if path == "/api/auth/request-otp":
            phone = re.sub(r"[^0-9+]", "", str(body.get("phone", "")))
            city = str(body.get("city", "Agadir"))
            if len(re.sub(r"\D", "", phone)) < 9:
                return self.send_json(400, {"error": "Enter a valid phone number"})
            if city not in CITIES:
                return self.send_json(400, {"error": "Choose a supported city"})
            if not DEMO_MODE:
                return self.send_json(503, {"error": "SMS provider is not configured; live OTP is disabled."})
            code = "123456"
            with db() as c:
                c.execute("INSERT INTO otps(phone,code,expires_at) VALUES(?,?,?) ON CONFLICT(phone) DO UPDATE SET code=excluded.code,expires_at=excluded.expires_at", (phone, code, int(time.time())+300))
            payload = {"ok": True, "message": "Demo OTP ready" if DEMO_MODE else "OTP sent"}
            if DEMO_MODE:
                payload["demo_code"] = code
            return self.send_json(200, payload)

        if path == "/api/auth/verify-otp":
            phone = re.sub(r"[^0-9+]", "", str(body.get("phone", "")))
            code = str(body.get("code", ""))
            role = str(body.get("role", "rider"))
            city = str(body.get("city", "Agadir"))
            if role not in ("rider", "driver") or city not in CITIES:
                return self.send_json(400, {"error": "Invalid role or city"})
            with db() as c:
                otp = c.execute("SELECT * FROM otps WHERE phone=? AND code=? AND expires_at>?", (phone, code, int(time.time()))).fetchone()
                if not otp:
                    return self.send_json(401, {"error": "Incorrect or expired code"})
                c.execute("DELETE FROM otps WHERE phone=?", (phone,))
                c.execute("INSERT INTO users(phone,role,city,created_at) VALUES(?,?,?,?) ON CONFLICT(phone) DO UPDATE SET role=excluded.role,city=excluded.city", (phone, role, city, now_iso()))
                user = c.execute("SELECT * FROM users WHERE phone=?", (phone,)).fetchone()
                token = secrets.token_urlsafe(32)
                c.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES(?,?,?)", (token, user["id"], int(time.time())+60*60*24*30))
            return self.send_json(200, {"token": token, "user": json_safe(user), "demo": DEMO_MODE})

        if path == "/api/rides":
            user = self.require_user()
            if not user:
                return
            if user["role"] != "rider":
                return self.send_json(403, {"error": "Switch to rider mode to request a ride"})
            city = str(body.get("city", user["city"]))
            pickup = str(body.get("pickup", "")).strip()[:180]
            destination = str(body.get("destination", "")).strip()[:180]
            vehicle = str(body.get("vehicle", "car"))
            payment = str(body.get("payment_method", "cash"))
            try:
                fare = int(body.get("proposed_fare", 0))
            except (TypeError, ValueError):
                fare = 0
            if city not in CITIES or not pickup or not destination or pickup == destination or fare < 10 or fare > 5000:
                return self.send_json(400, {"error": "Check city, route and fare"})
            if vehicle not in ("car", "taxi", "moto") or payment not in ("cash", "card"):
                return self.send_json(400, {"error": "Invalid vehicle or payment method"})
            coords = [body.get("pickup_lat"), body.get("pickup_lon"), body.get("destination_lat"), body.get("destination_lon")]
            with db() as c:
                cur = c.execute("INSERT INTO rides(rider_id,city,pickup,destination,pickup_lat,pickup_lon,destination_lat,destination_lon,vehicle,proposed_fare,payment_method,payment_status,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (user["id"], city, pickup, destination, *coords, vehicle, fare, payment, "test_pending" if payment == "card" else "cash_due", "searching", now_iso(), now_iso()))
                ride_id = cur.lastrowid
                c.execute("INSERT INTO payment_events(ride_id,method,status,created_at) VALUES(?,?,?,?)", (ride_id, payment, "test_pending" if payment == "card" else "cash_due", now_iso()))
                ride = c.execute("SELECT * FROM rides WHERE id=?", (ride_id,)).fetchone()
            return self.send_json(201, {"ride": json_safe(ride), "notice": "Card payment is test-only; no real charge was made." if payment == "card" else "Cash due to driver after the trip."})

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
            with db() as c:
                ride = c.execute("SELECT * FROM rides WHERE id=?", (ride_id,)).fetchone()
                if not ride:
                    return self.send_json(404, {"error": "Ride not found"})
                if action == "offers":
                    if user["role"] != "driver" or ride["rider_id"] == user["id"] or ride["status"] not in ("searching", "offered"):
                        return self.send_json(403, {"error": "Offer not allowed"})
                    amount = int(body.get("amount", 0))
                    eta = max(1, min(180, int(body.get("eta_minutes", 5))))
                    note = str(body.get("note", ""))[:200]
                    if amount < 10 or amount > 5000:
                        return self.send_json(400, {"error": "Offer must be between 10 and 5000 DH"})
                    c.execute("INSERT INTO offers(ride_id,driver_id,amount,eta_minutes,note,status,created_at) VALUES(?,?,?,?,?,'pending',?) ON CONFLICT(ride_id,driver_id) DO UPDATE SET amount=excluded.amount,eta_minutes=excluded.eta_minutes,note=excluded.note,status='pending',created_at=excluded.created_at", (ride_id, user["id"], amount, eta, note, now_iso()))
                    c.execute("UPDATE rides SET status='offered',updated_at=? WHERE id=? AND status='searching'", (now_iso(), ride_id))
                    offer = c.execute("SELECT * FROM offers WHERE ride_id=? AND driver_id=?", (ride_id, user["id"])).fetchone()
                    return self.send_json(201, {"offer": json_safe(offer)})
                if action == "accept":
                    if user["role"] != "rider" or ride["rider_id"] != user["id"]:
                        return self.send_json(403, {"error": "Only the rider can accept an offer"})
                    offer_id = int(body.get("offer_id", 0))
                    offer = c.execute("SELECT * FROM offers WHERE id=? AND ride_id=? AND status='pending'", (offer_id, ride_id)).fetchone()
                    if not offer:
                        return self.send_json(404, {"error": "Offer not found"})
                    c.execute("UPDATE offers SET status=CASE WHEN id=? THEN 'accepted' ELSE 'declined' END WHERE ride_id=?", (offer_id, ride_id))
                    c.execute("UPDATE rides SET driver_id=?,agreed_fare=?,status='accepted',updated_at=? WHERE id=?", (offer["driver_id"], offer["amount"], now_iso(), ride_id))
                    return self.send_json(200, {"ok": True, "status": "accepted", "agreed_fare": offer["amount"]})
                if action == "status":
                    if user["role"] != "driver" or ride["driver_id"] != user["id"]:
                        return self.send_json(403, {"error": "Only the assigned driver can update this ride"})
                    new_status = str(body.get("status", ""))
                    allowed = {"accepted": "driver_arriving", "driver_arriving": "on_trip", "on_trip": "completed"}
                    if allowed.get(ride["status"]) != new_status:
                        return self.send_json(400, {"error": "Invalid ride status transition"})
                    c.execute("UPDATE rides SET status=?,updated_at=? WHERE id=?", (new_status, now_iso(), ride_id))
                    if new_status == "completed" and ride["payment_method"] == "card":
                        c.execute("UPDATE rides SET payment_status='test_succeeded' WHERE id=?", (ride_id,))
                        c.execute("INSERT INTO payment_events(ride_id,method,status,created_at) VALUES(?,?,?,?)", (ride_id, "card", "test_succeeded_no_charge", now_iso()))
                    return self.send_json(200, {"ok": True, "status": new_status})
                if action == "cancel":
                    if user["role"] != "rider" or ride["rider_id"] != user["id"] or ride["status"] not in ("searching", "offered"):
                        return self.send_json(403, {"error": "Ride cannot be cancelled"})
                    c.execute("UPDATE rides SET status='cancelled',updated_at=? WHERE id=?", (now_iso(), ride_id))
                    c.execute("UPDATE offers SET status='cancelled' WHERE ride_id=? AND status='pending'", (ride_id,))
                    return self.send_json(200, {"ok": True, "status": "cancelled"})
            return self.send_json(404, {"error": "Unknown ride action"})

        return self.send_json(404, {"error": "API route not found"})

    def do_HEAD(self):
        return super().do_HEAD()


def main():
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"SimpleRide development server on 0.0.0.0:{PORT} (DEMO_MODE={DEMO_MODE})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

if __name__ == "__main__":
    main()
