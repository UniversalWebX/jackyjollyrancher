import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime
from functools import wraps
from zoneinfo import ZoneInfo

from flask import (Flask, abort, flash, jsonify, redirect, render_template,
                   request, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix

DATABASE_URL = os.environ.get("DATABASE_URL", "")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
TZ = ZoneInfo(os.environ.get("TIMEZONE", "America/Vancouver"))
SQLITE_PATH = os.environ.get("SQLITE_PATH", "jolly.db")
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("RENDER") is not None,
    PERMANENT_SESSION_LIFETIME=60 * 60 * 12,
)

if USE_PG:
    import psycopg

_write_lock = threading.Lock()
DEFAULT_CANDY = "Jolly Rancher"


# ---------- database ----------
class DB:
    """Tiny wrapper so the same SQL (written with ?) runs on Postgres and SQLite."""

    def __init__(self):
        if USE_PG:
            self.conn = psycopg.connect(DATABASE_URL, autocommit=False)
        else:
            self.conn = sqlite3.connect(SQLITE_PATH)
        self.conn.row_factory = None

    def q(self, sql, params=()):
        if USE_PG:
            sql = sql.replace("?", "%s")
        cur = self.conn.cursor()
        cur.execute(sql, params)
        return cur

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.conn.rollback()
        else:
            self.conn.commit()
        self.conn.close()


def init_db():
    pk = "BIGSERIAL PRIMARY KEY" if USE_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    with DB() as db:
        db.q(f"""CREATE TABLE IF NOT EXISTS orders (
            id {pk},
            name TEXT NOT NULL,
            name_key TEXT NOT NULL,
            candy TEXT NOT NULL DEFAULT 'Jolly Rancher',
            day TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new')""")
        # migrate databases created before the candy column existed
        if USE_PG:
            db.q("ALTER TABLE orders ADD COLUMN IF NOT EXISTS candy TEXT NOT NULL DEFAULT 'Jolly Rancher'")
        else:
            cols = [r[1] for r in db.q("PRAGMA table_info(orders)").fetchall()]
            if "candy" not in cols:
                db.q("ALTER TABLE orders ADD COLUMN candy TEXT NOT NULL DEFAULT 'Jolly Rancher'")
        db.q("CREATE INDEX IF NOT EXISTS idx_orders_key_day ON orders(name_key, day)")
        db.q("""CREATE TABLE IF NOT EXISTS allowances (
            name_key TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            daily_limit INTEGER NOT NULL)""")
        db.q("""CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL)""")


init_db()


# ---------- helpers ----------
def norm(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip()


def key_of(name: str) -> str:
    return norm(name).casefold()


def today() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def default_limit(db) -> int:
    row = db.q("SELECT value FROM settings WHERE key='default_limit'").fetchone()
    return int(row[0]) if row else 1


def limit_for(db, name_key: str) -> int:
    row = db.q("SELECT daily_limit FROM allowances WHERE name_key=?", (name_key,)).fetchone()
    return int(row[0]) if row else default_limit(db)


# very small in-memory rate limiter (per IP) to blunt spam
_hits = {}


def rate_limited(bucket: str, max_hits: int, window: int) -> bool:
    now = time.time()
    k = (bucket, request.remote_addr)
    hits = [t for t in _hits.get(k, []) if now - t < window]
    hits.append(now)
    _hits[k] = hits
    if len(_hits) > 5000:
        _hits.clear()
    return len(hits) > max_hits


def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


def check_csrf():
    sent = request.form.get("csrf") or request.headers.get("X-CSRF", "")
    if not hmac.compare_digest(sent, session.get("csrf", "")):
        abort(400)


def admin_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not session.get("admin"):
            return redirect(url_for("admin_login"))
        if request.method == "POST":
            check_csrf()
        return f(*a, **kw)
    return wrapper


# ---------- public ----------
@app.get("/")
def index():
    return render_template("index.html")


@app.post("/order")
def order():
    name = norm(request.form.get("name", ""))
    other = norm(request.form.get("other", ""))
    candy = other or DEFAULT_CANDY
    if not name or len(name) > 40:
        return render_template("index.html", other=other, error="Please enter your name (up to 40 characters)."), 400
    if len(candy) > 40:
        return render_template("index.html", name=name, other=other, error="Candy name is too long (max 40 characters)."), 400
    if rate_limited("order", 15, 60):
        return render_template("index.html", name=name, other=other, error="Slow down a little and try again in a minute."), 429

    nk, day = key_of(name), today()
    with _write_lock, DB() as db:
        used = db.q("SELECT COUNT(*) FROM orders WHERE name_key=? AND day=?", (nk, day)).fetchone()[0]
        limit = limit_for(db, nk)
        if used >= limit:
            return render_template(
                "index.html", name=name, other=other,
                error=f"Sorry {name}, you've already ordered your Jolly Rancher for today. Come back tomorrow!"), 429
        db.q("INSERT INTO orders (name, name_key, candy, day, created_at) VALUES (?,?,?,?,?)",
             (name, nk, candy, day, datetime.now(TZ).isoformat(timespec="seconds")))
    return render_template("index.html", success=name, candy=candy)


@app.get("/healthz")
def healthz():
    with DB() as db:
        db.q("SELECT 1").fetchone()
    return "ok"


# ---------- admin ----------
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        if rate_limited("login", 8, 300):
            return render_template("login.html", error="Too many attempts. Wait a few minutes."), 429
        pw = request.form.get("password", "")
        if ADMIN_PASSWORD and hmac.compare_digest(pw.encode(), ADMIN_PASSWORD.encode()):
            session.clear()
            session["admin"] = True
            session.permanent = True
            return redirect(url_for("admin"))
        return render_template("login.html", error="Wrong password."), 401
    if not ADMIN_PASSWORD:
        return render_template("login.html", error="ADMIN_PASSWORD is not set on the server."), 500
    return render_template("login.html")


@app.post("/admin/logout")
@admin_required
def admin_logout():
    session.clear()
    return redirect(url_for("index"))


def load_admin_data():
    day = today()
    with DB() as db:
        orders = db.q("SELECT id, name, created_at, status, day, candy FROM orders ORDER BY id DESC LIMIT 500").fetchall()
        allow = db.q("""SELECT a.name_key, a.display_name, a.daily_limit,
                        (SELECT COUNT(*) FROM orders o WHERE o.name_key=a.name_key AND o.day=?)
                        FROM allowances a ORDER BY a.display_name""", (day,)).fetchall()
        dl = default_limit(db)
        today_count = db.q("SELECT COUNT(*) FROM orders WHERE day=?", (day,)).fetchone()[0]
    return {
        "day": day, "default_limit": dl, "today_count": today_count,
        "orders": [dict(id=r[0], name=r[1], created_at=r[2], status=r[3], day=r[4], candy=r[5]) for r in orders],
        "allowances": [dict(key=r[0], name=r[1], limit=r[2], used=r[3]) for r in allow],
    }


@app.get("/admin")
@admin_required
def admin():
    return render_template("admin.html", **load_admin_data())


@app.get("/admin/data")
@admin_required
def admin_data():
    return jsonify(load_admin_data())


@app.post("/admin/limit")
@admin_required
def admin_set_limit():
    name = norm(request.form.get("name", ""))
    try:
        limit = int(request.form.get("limit", ""))
    except ValueError:
        limit = -1
    if not name or not (0 <= limit <= 100):
        flash("Enter a name and a daily limit between 0 and 100.", "err")
        return redirect(url_for("admin"))
    nk = key_of(name)
    with _write_lock, DB() as db:
        db.q("""INSERT INTO allowances (name_key, display_name, daily_limit) VALUES (?,?,?)
                ON CONFLICT (name_key) DO UPDATE SET daily_limit=excluded.daily_limit,
                display_name=excluded.display_name""", (nk, name, limit))
    flash(f"{name} can now order {limit} per day.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/limit/delete")
@admin_required
def admin_del_limit():
    with _write_lock, DB() as db:
        db.q("DELETE FROM allowances WHERE name_key=?", (request.form.get("key", ""),))
    flash("Override removed (back to the default limit).", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/default")
@admin_required
def admin_default():
    try:
        v = int(request.form.get("limit", ""))
        assert 0 <= v <= 100
    except (ValueError, AssertionError):
        flash("Default limit must be a number from 0 to 100.", "err")
        return redirect(url_for("admin"))
    with _write_lock, DB() as db:
        db.q("""INSERT INTO settings (key, value) VALUES ('default_limit', ?)
                ON CONFLICT (key) DO UPDATE SET value=excluded.value""", (str(v),))
    flash(f"Default daily limit set to {v}.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/order/<int:oid>/status")
@admin_required
def admin_status(oid):
    status = "done" if request.form.get("status") == "done" else "new"
    with _write_lock, DB() as db:
        db.q("UPDATE orders SET status=? WHERE id=?", (status, oid))
    return redirect(url_for("admin"))


@app.post("/admin/order/<int:oid>/delete")
@admin_required
def admin_delete(oid):
    with _write_lock, DB() as db:
        db.q("DELETE FROM orders WHERE id=?", (oid,))
    return redirect(url_for("admin"))


if __name__ == "__main__":
    app.run(debug=True, port=int(os.environ.get("PORT", 5000)))
