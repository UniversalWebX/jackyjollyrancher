import atexit
import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from functools import wraps
from zoneinfo import ZoneInfo

import segno
from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template,
                   request, send_from_directory, session, url_for)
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
COLORS = ["Any", "Blue", "Red", "Green", "Purple", "Orange", "Pink"]
SITE_URL = os.environ.get("SITE_URL", "").strip()   # optional: force the address used in the QR code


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
            color TEXT NOT NULL DEFAULT '',
            day TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new')""")
        # migrate databases created before the candy column existed
        if USE_PG:
            db.q("ALTER TABLE orders ADD COLUMN IF NOT EXISTS candy TEXT NOT NULL DEFAULT 'Jolly Rancher'")
            db.q("ALTER TABLE orders ADD COLUMN IF NOT EXISTS color TEXT NOT NULL DEFAULT ''")
        else:
            cols = [r[1] for r in db.q("PRAGMA table_info(orders)").fetchall()]
            if "candy" not in cols:
                db.q("ALTER TABLE orders ADD COLUMN candy TEXT NOT NULL DEFAULT 'Jolly Rancher'")
            if "color" not in cols:
                db.q("ALTER TABLE orders ADD COLUMN color TEXT NOT NULL DEFAULT ''")
        db.q("CREATE INDEX IF NOT EXISTS idx_orders_key_day ON orders(name_key, day)")
        db.q("""CREATE TABLE IF NOT EXISTS allowances (
            name_key TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            daily_limit INTEGER NOT NULL)""")
        db.q("""CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL)""")


init_db()


# ---------- GitHub backup (survives restarts / free-plan sleep / expired databases) ----------
# Every change is saved as one JSON file on a branch of a PRIVATE GitHub repo using a token.
# On startup, if the database is empty, the data is restored from that file.
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GH_REPO = os.environ.get("GITHUB_REPO", "")          # e.g. "YourName/jolly-data" (use a PRIVATE repo)
GH_BRANCH = os.environ.get("GITHUB_BRANCH", "jolly-data")
GH_PATH = os.environ.get("GITHUB_DATA_PATH", "jolly-data.json")
GH_API = os.environ.get("GITHUB_API", "https://api.github.com")
GH_ON = bool(GH_TOKEN and GH_REPO)
GH_POLL = max(10, int(os.environ.get("GITHUB_POLL_SECONDS", "30")))

backup_state = {"enabled": GH_ON, "ready": False, "last_ok": None, "last_loaded": None, "error": None, "load_error": None}
_dirty = threading.Event()
_last_pushed_hash = None
_last_sha = None
_push_lock = threading.RLock()


def _gh(method, path, body=None):
    req = urllib.request.Request(
        f"{GH_API}/repos/{GH_REPO}{path}", method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "jolly-orders",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, None


def _ensure_branch():
    code, _ = _gh("GET", f"/branches/{GH_BRANCH}")
    if code == 200:
        return
    if code != 404:
        raise RuntimeError(f"GitHub branch check failed ({code}). Check GITHUB_TOKEN / GITHUB_REPO.")
    code, repo = _gh("GET", "")
    if code != 200:
        raise RuntimeError(f"Cannot read repo {GH_REPO} ({code}). Token needs Contents read/write on it.")
    code, ref = _gh("GET", f"/git/ref/heads/{repo['default_branch']}")
    if code != 200:
        raise RuntimeError(f"Repo has no commits yet ({code}). Add a README to it first.")
    code, _ = _gh("POST", "/git/refs", {"ref": f"refs/heads/{GH_BRANCH}", "sha": ref["object"]["sha"]})
    if code not in (200, 201):
        raise RuntimeError(f"Could not create branch {GH_BRANCH} ({code}).")


def _fetch_remote():
    """Returns (data_dict_or_None, sha_or_None)."""
    code, js = _gh("GET", f"/contents/{GH_PATH}?ref={GH_BRANCH}")
    if code == 404:
        return None, None
    if code != 200:
        raise RuntimeError(f"Could not read backup file ({code}).")
    return json.loads(base64.b64decode(js["content"])), js["sha"]


def snapshot():
    with DB() as db:
        return {
            "version": 1,
            "orders": [list(r) for r in db.q(
                "SELECT id, name, name_key, candy, day, created_at, status, color FROM orders ORDER BY id").fetchall()],
            "allowances": [list(r) for r in db.q(
                "SELECT name_key, display_name, daily_limit FROM allowances ORDER BY name_key").fetchall()],
            "settings": [list(r) for r in db.q("SELECT key, value FROM settings ORDER BY key").fetchall()],
        }


def _valid(data):
    try:
        return (isinstance(data, dict)
                and all(len(r) in (7, 8) for r in data.get("orders", []))
                and all(len(r) == 3 for r in data.get("allowances", []))
                and all(len(r) == 2 for r in data.get("settings", [])))
    except TypeError:
        return False


def replace_all(data):
    """Replace the whole database with the contents of the backup file (all-or-nothing)."""
    with _write_lock, DB() as db:
        for t in ("orders", "allowances", "settings"):
            db.q(f"DELETE FROM {t}")
        for r in data.get("orders", []):
            r = list(r) + [""] * (8 - len(r))      # older backup files have no color column
            db.q("INSERT INTO orders (id, name, name_key, candy, day, created_at, status, color) VALUES (?,?,?,?,?,?,?,?)", r)
        for r in data.get("allowances", []):
            db.q("INSERT INTO allowances (name_key, display_name, daily_limit) VALUES (?,?,?)", r)
        for r in data.get("settings", []):
            db.q("INSERT INTO settings (key, value) VALUES (?,?)", r)
        if USE_PG:
            db.q("SELECT setval(pg_get_serial_sequence('orders','id'), COALESCE((SELECT MAX(id) FROM orders),0)+1, false)")


def _hash(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _load_remote(data, sha):
    global _last_pushed_hash, _last_sha
    if not _valid(data):
        raise RuntimeError("jolly-data.json on GitHub isn't in the expected format; ignored (nothing was changed).")
    replace_all(data)
    _last_pushed_hash, _last_sha = _hash(data), sha
    backup_state["last_loaded"] = datetime.now(TZ).isoformat(timespec="seconds")


def _prepare():
    """Make sure the branch exists, then load the GitHub copy into the database. GitHub is the source of
    truth. Nothing is ever pushed before this has succeeded, so a failed start can't wipe the backup."""
    global _last_sha
    with _push_lock:
        _ensure_branch()
        data, sha = _fetch_remote()
        if data is not None:
            _load_remote(data, sha)
        backup_state["ready"] = True
        backup_state["error"] = None


def check_remote():
    """Pick up changes made directly to the file on GitHub (e.g. you edited it by hand)."""
    with _push_lock:
        if not backup_state["ready"] or _dirty.is_set():
            return                      # unsaved local changes win; they get pushed first
        data, sha = _fetch_remote()
        if data is None or sha == _last_sha:
            backup_state["load_error"] = None
            return
        if _dirty.is_set():
            return
        _load_remote(data, sha)
        backup_state["load_error"] = None


def _poll_worker():
    while True:
        time.sleep(GH_POLL)
        try:
            check_remote()
        except Exception as e:
            backup_state["load_error"] = str(e)


def push_now():
    global _last_pushed_hash, _last_sha
    with _push_lock:
        if not backup_state["ready"]:
            _prepare()
        snap = snapshot()
        text = json.dumps(snap, sort_keys=True)
        h = hashlib.sha256(text.encode()).hexdigest()
        if h == _last_pushed_hash:
            return
        for attempt in range(3):
            _, sha = _fetch_remote()
            body = {"message": "Save data " + datetime.now(TZ).isoformat(timespec="seconds"),
                    "content": base64.b64encode(json.dumps(snap, indent=1, sort_keys=True).encode()).decode(),
                    "branch": GH_BRANCH}
            if sha:
                body["sha"] = sha
            code, res = _gh("PUT", f"/contents/{GH_PATH}", body)
            if code in (200, 201):
                _last_pushed_hash = h
                _last_sha = ((res or {}).get("content") or {}).get("sha")
                backup_state["last_ok"] = datetime.now(TZ).isoformat(timespec="seconds")
                backup_state["error"] = None
                return
            if code not in (409, 422):
                break
            time.sleep(1)
        raise RuntimeError(f"Saving backup failed ({code}).")


def _backup_worker():
    while True:
        _dirty.wait()
        time.sleep(3)            # batch rapid changes into one commit
        try:
            with _push_lock:
                _dirty.clear()
                push_now()
        except Exception as e:
            backup_state["error"] = str(e)
            time.sleep(30)
            _dirty.set()          # try again


def _flush_at_exit():
    if GH_ON and _dirty.is_set():
        try:
            push_now()
        except Exception:
            pass


if GH_ON:
    try:
        _prepare()
    except Exception as e:                      # start anyway; worker keeps retrying before it ever writes
        backup_state["error"] = str(e)
    threading.Thread(target=_backup_worker, daemon=True).start()
    threading.Thread(target=_poll_worker, daemon=True).start()
    atexit.register(_flush_at_exit)
    _dirty.set()   # always save once at startup (skipped if identical), so data already in the DB gets backed up


@app.after_request
def _mark_dirty(resp):
    if (GH_ON and request.method == "POST" and resp.status_code < 400
            and request.path not in ("/admin/login", "/admin/logout")):
        _dirty.set()
    return resp


def backup_text():
    if not GH_ON:
        return "Backup: off (set GITHUB_TOKEN and GITHUB_REPO to keep data across restarts)"
    if backup_state["error"] or backup_state["load_error"]:
        return "Backup problem: " + (backup_state["error"] or backup_state["load_error"])
    if not backup_state["ready"]:
        return "Backup: connecting..."
    t = lambda v: v.replace("T", " ")
    parts = ["Backup: connected to GitHub"]
    if backup_state["last_ok"]:
        parts.append("last saved " + t(backup_state["last_ok"]))
    if backup_state["last_loaded"]:
        parts.append("last loaded from GitHub " + t(backup_state["last_loaded"]))
    return ", ".join(parts)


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


@app.context_processor
def inject_colors():
    return {"colors": COLORS}


@app.get("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "favicon.ico", max_age=86400)


def _qr(kind):
    url = SITE_URL or request.url_root
    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind=kind, scale=12 if kind == "png" else 10, border=3, dark="#1c2230")
    headers = {"Cache-Control": "public, max-age=3600"}
    if request.args.get("download"):
        headers["Content-Disposition"] = f'attachment; filename="jacky-jolly-ranchers-qr.{kind}"'
    return Response(buf.getvalue(), mimetype="image/svg+xml" if kind == "svg" else "image/png", headers=headers)


@app.get("/qr.svg")
def qr_svg():
    return _qr("svg")


@app.get("/qr.png")
def qr_png():
    return _qr("png")


@app.post("/order")
def order():
    name = norm(request.form.get("name", ""))
    other = norm(request.form.get("other", ""))
    candy = other or DEFAULT_CANDY
    color = request.form.get("color", "Any")
    color = "" if other else (color if color in COLORS else "Any")
    label = candy if not color else f"{candy} ({color if color != 'Any' else 'any color'})"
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
        db.q("INSERT INTO orders (name, name_key, candy, color, day, created_at) VALUES (?,?,?,?,?,?)",
             (name, nk, candy, color, day, datetime.now(TZ).isoformat(timespec="seconds")))
    return render_template("index.html", success=name, candy=label)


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
        orders = db.q("SELECT id, name, created_at, status, day, candy, color FROM orders ORDER BY id DESC LIMIT 500").fetchall()
        allow = db.q("""SELECT a.name_key, a.display_name, a.daily_limit,
                        (SELECT COUNT(*) FROM orders o WHERE o.name_key=a.name_key AND o.day=?)
                        FROM allowances a ORDER BY a.display_name""", (day,)).fetchall()
        dl = default_limit(db)
        today_count = db.q("SELECT COUNT(*) FROM orders WHERE day=?", (day,)).fetchone()[0]
    return {
        "day": day, "default_limit": dl, "today_count": today_count,
        "backup": backup_text(),
        "orders": [dict(id=r[0], name=r[1], created_at=r[2], status=r[3], day=r[4], candy=r[5], color=r[6]) for r in orders],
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
