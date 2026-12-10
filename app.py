import atexit
import csv
import io
import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

from flask import (Flask, Response, abort, g, flash, jsonify, redirect, render_template, send_file,
                   request, send_from_directory, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix

from validation import (clean_contact, clean_phone, fmt_phone, match_roster, name_key, name_tokens,
                        parse_roster, validate_name)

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
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
)

if USE_PG:
    import psycopg

_write_lock = threading.Lock()
DEFAULT_CANDY = "Jolly Rancher"
MAX_QTY = 1                                           # one item per order
MAX_IDS = 16                                          # grouped legacy order rows an admin action can touch at once
# Everything is free. Set the ALL_FREE environment variable to 0 on Render to bring prices (and custom candy pricing) back.
ALL_FREE = os.environ.get("ALL_FREE", "1") != "0"
STAFF = ["Jacky", "Naveed", "Darian", "Mani 🐒"]        # fixed staff profiles; each has their own login and activity log
# small bulk surcharge: (minimum quantity, percent added to each piece), checked from the biggest tier down
BULK_TIERS = ((12, 50), (8, 35), (5, 20), (3, 10))


def bulk_percent(qty):
    return next((p for n, p in BULK_TIERS if qty >= n), 0)


def round5(cents):
    """Round to the nearest 5 cents (the smallest coin) so every price and payout can be paid in coins."""
    return int(math.floor(cents / 5 + 0.5)) * 5
COLORS = ["Any", "Blue", "Red", "Green", "Purple", "Pink"]
# Business hours (Mon-Fri, local time): shown on the shop and the poster
OPEN_AT, CLOSE_AT = "08:30", "15:00"
HOURS_TEXT = "8:30 AM \u2013 3:00 PM"
# Menu: (name, price in cents). Jolly Rancher has no fixed price here because it depends on the color (10c any / 25c chosen).
# Every item can be marked out of stock in the admin panel. Prices of the extras were set at roughly 1.5x-2x store cost.
MENU = [
    (DEFAULT_CANDY, None),
    ("Jolly Rancher gummies (mini pack)", 50),
    ("Rockets", 75),
    ("Aero", 50),
    ("Gum (1 piece)", 25),
    ("Gum (whole pack)", 225),
    ("Sour Patch Kids (handful)", 125),
    ("Maynards Fuzzy Peach (handful)", 125),
    ("Hershey milk chocolate bar", 150),
    ("Skor bar", 150),
    ("Chocolate toonies", 175),
    ("Small Kit-Kat bar", 50),
    ("Full Size Kit-Kat Bar", 200),
    ("Chips Ahoy bag", 350),
]
# Built-in product photos (static/products) are matched by keyword in product_img() below. Photos staff upload in the Menu tab win.


def product_img(name):
    """Built-in photo for a menu item, matched on keywords so renamed or custom items still get one."""
    s = re.sub(r"[^a-z0-9 ]", "", name.lower().replace("-", ""))
    if s.startswith("jolly rancher"):
        return "gummies" if "gummies" in s or "gummy" in s else ("jolly" if s.strip() == "jolly rancher" else "")
    if "kitkat" in s.replace(" ", ""):
        return "minikitkat" if ("mini" in s or "small" in s) else "kitkat"
    for key, img in (("rocket", "rockets"), ("aero", "aero"), ("chips ahoy", "chips"), ("sour patch", "sour"),
                     ("maynards", "maynards"), ("fuzzy peach", "maynards"), ("excel", "gum"), ("gum", "gum")):
        if key in s:
            return img
    return ""
# MENU above is only the starting menu. The live menu is edited in the admin page and kept in the database
# (settings key "menu"), so it survives restarts and is included in the GitHub backup.
MAX_PDF = 600_000      # bytes; the schedule PDF is kept in the database/backup
FULFILLED_TTL = 3600   # fulfilled orders disappear from the admin list after this many seconds


# ---------- database ----------
class DB:
    """Tiny wrapper so the same SQL (written with ?) runs on Postgres and SQLite."""

    def __init__(self):
        if USE_PG:
            self.conn = psycopg.connect(DATABASE_URL, autocommit=False)
        else:
            # Wait up to 30s for a competing writer instead of failing with "database is locked".
            # Plain rollback journal (not WAL): WAL needs shared-memory files that Render's disk can't
            # always provide, which showed up as "disk I/O error". DELETE also converts a DB left in WAL mode.
            self.conn = sqlite3.connect(SQLITE_PATH, timeout=30)
            self.conn.execute("PRAGMA busy_timeout=30000")
            try:
                self.conn.execute("PRAGMA journal_mode=DELETE")
            except sqlite3.Error:
                pass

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
            phone TEXT NOT NULL DEFAULT '',
            fulfilled_at TEXT NOT NULL DEFAULT '',
            day TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new')""")
        # migrate databases created before the candy column existed
        if USE_PG:
            db.q("ALTER TABLE orders ADD COLUMN IF NOT EXISTS candy TEXT NOT NULL DEFAULT 'Jolly Rancher'")
            db.q("ALTER TABLE orders ADD COLUMN IF NOT EXISTS color TEXT NOT NULL DEFAULT ''")
            db.q("ALTER TABLE orders ADD COLUMN IF NOT EXISTS phone TEXT NOT NULL DEFAULT ''")
            db.q("ALTER TABLE orders ADD COLUMN IF NOT EXISTS fulfilled_at TEXT NOT NULL DEFAULT ''")
            db.q("ALTER TABLE orders ADD COLUMN IF NOT EXISTS pickup TEXT NOT NULL DEFAULT ''")
            db.q("ALTER TABLE orders ADD COLUMN IF NOT EXISTS qty INTEGER NOT NULL DEFAULT 1")
        else:
            cols = [r[1] for r in db.q("PRAGMA table_info(orders)").fetchall()]
            if "candy" not in cols:
                db.q("ALTER TABLE orders ADD COLUMN candy TEXT NOT NULL DEFAULT 'Jolly Rancher'")
            if "color" not in cols:
                db.q("ALTER TABLE orders ADD COLUMN color TEXT NOT NULL DEFAULT ''")
            if "phone" not in cols:
                db.q("ALTER TABLE orders ADD COLUMN phone TEXT NOT NULL DEFAULT ''")
            if "fulfilled_at" not in cols:
                db.q("ALTER TABLE orders ADD COLUMN fulfilled_at TEXT NOT NULL DEFAULT ''")
            if "pickup" not in cols:
                db.q("ALTER TABLE orders ADD COLUMN pickup TEXT NOT NULL DEFAULT ''")
            if "qty" not in cols:
                db.q("ALTER TABLE orders ADD COLUMN qty INTEGER NOT NULL DEFAULT 1")
        # orders already marked fulfilled before this feature: start their one-hour timer now
        db.q("UPDATE orders SET fulfilled_at=? WHERE status='done' AND fulfilled_at=''",
             (datetime.now(TZ).isoformat(timespec="seconds"),))
        db.q("CREATE INDEX IF NOT EXISTS idx_orders_phone_day ON orders(phone, day)")
        db.q("""CREATE TABLE IF NOT EXISTS accounts (
            phone TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            name_key TEXT NOT NULL,
            created_at TEXT NOT NULL)""")
        db.q("CREATE INDEX IF NOT EXISTS idx_orders_key_day ON orders(name_key, day)")
        db.q("""CREATE TABLE IF NOT EXISTS allowances (
            name_key TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            daily_limit INTEGER NOT NULL)""")
        db.q("""CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
        # chat between each account and the admins; seen = the *other* side has read it
        db.q(f"""CREATE TABLE IF NOT EXISTS messages (
            id {pk},
            phone TEXT NOT NULL,
            sender TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            seen INTEGER NOT NULL DEFAULT 0)""")
        db.q("CREATE INDEX IF NOT EXISTS idx_messages_phone ON messages(phone, id)")
        # alerts: browser push subscriptions, and an optional email for people who signed up with a phone number
        db.q("""CREATE TABLE IF NOT EXISTS push_subs (
            endpoint TEXT PRIMARY KEY, phone TEXT NOT NULL, sub TEXT NOT NULL, created_at TEXT NOT NULL)""")
        db.q("CREATE TABLE IF NOT EXISTS notify (phone TEXT PRIMARY KEY, email TEXT NOT NULL)")
        # sales ledger: one row per sale, created automatically for each order and freely editable by the admin
        db.q(f"""CREATE TABLE IF NOT EXISTS sales (
            id {pk},
            order_id BIGINT NOT NULL DEFAULT 0,
            day TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            item TEXT NOT NULL DEFAULT '',
            color TEXT NOT NULL DEFAULT '',
            pickup TEXT NOT NULL DEFAULT '',
            cents INTEGER NOT NULL DEFAULT 0,
            paid INTEGER NOT NULL DEFAULT 0,
            note TEXT NOT NULL DEFAULT '',
            qty INTEGER NOT NULL DEFAULT 1)""")
        if USE_PG:
            db.q("ALTER TABLE sales ADD COLUMN IF NOT EXISTS qty INTEGER NOT NULL DEFAULT 1")
        elif "qty" not in [r[1] for r in db.q("PRAGMA table_info(sales)").fetchall()]:
            db.q("ALTER TABLE sales ADD COLUMN qty INTEGER NOT NULL DEFAULT 1")
        db.q("CREATE INDEX IF NOT EXISTS idx_sales_day ON sales(day)")
        # staff-only chat (recipient 'all' = group chat, otherwise a staff name) and the activity log
        db.q(f"""CREATE TABLE IF NOT EXISTS staff_msgs (
            id {pk},
            sender TEXT NOT NULL,
            recipient TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL)""")
        db.q(f"""CREATE TABLE IF NOT EXISTS logs (
            id {pk},
            at TEXT NOT NULL,
            staff TEXT NOT NULL,
            action TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '')""")


def merge_pieces(db):
    """Older versions saved one order row (and one sales row) per piece. Fold pieces that were ordered together into one
    row with a quantity. Safe to run any time: it only merges rows that are identical apart from their id."""
    groups = {}
    for r in db.q("SELECT id, name, name_key, candy, color, phone, day, created_at, status, fulfilled_at, pickup, qty "
                  "FROM orders ORDER BY id").fetchall():
        groups.setdefault(tuple(r[1:11]), []).append((r[0], r[11]))
    for ids in groups.values():
        if len(ids) < 2:
            continue
        keep = ids[0][0]
        db.q("UPDATE orders SET qty=? WHERE id=?", (sum(q for _, q in ids), keep))
        for oid, _ in ids[1:]:
            srows = db.q("SELECT cents, qty FROM sales WHERE order_id=?", (oid,)).fetchall()
            if srows:
                kept = db.q("SELECT id FROM sales WHERE order_id=? ORDER BY id LIMIT 1", (keep,)).fetchone()
                if kept:
                    db.q("UPDATE sales SET cents=cents+?, qty=qty+? WHERE id=?",
                         (sum(c for c, _ in srows), sum(q for _, q in srows), kept[0]))
                    db.q("DELETE FROM sales WHERE order_id=?", (oid,))
                else:                                     # keep has no sales row yet: adopt this one
                    first = db.q("SELECT MIN(id) FROM sales WHERE order_id=?", (oid,)).fetchone()[0]
                    db.q("UPDATE sales SET order_id=? WHERE id=?", (keep, first))
                    extra = db.q("SELECT cents, qty FROM sales WHERE order_id=?", (oid,)).fetchall()
                    if extra:
                        db.q("UPDATE sales SET cents=cents+?, qty=qty+? WHERE id=?",
                             (sum(c for c, _ in extra), sum(q for _, q in extra), first))
                        db.q("DELETE FROM sales WHERE order_id=?", (oid,))
            db.q("DELETE FROM orders WHERE id=?", (oid,))


def rename_staff(db):
    """Mansack is now 'Mani 🐒': carry his old chat, log and push history over (also after a restore from an old backup)."""
    old, new = "Mansack", "Mani 🐒"
    db.q("UPDATE staff_msgs SET sender=? WHERE sender=?", (new, old))
    db.q("UPDATE staff_msgs SET recipient=? WHERE recipient=?", (new, old))
    db.q("UPDATE logs SET staff=? WHERE staff=?", (new, old))
    db.q("UPDATE messages SET sender=? WHERE sender=?", ("admin:" + new, "admin:" + old))
    db.q("UPDATE push_subs SET phone=? WHERE phone=?", ("staff:" + new, "staff:" + old))
    if not get_setting(db, "team_read:" + new, "") and get_setting(db, "team_read:" + old, ""):
        put_setting(db, "team_read:" + new, get_setting(db, "team_read:" + old, ""))


init_db()
with DB() as _mdb:
    merge_pieces(_mdb)


# ---------- GitHub backup (survives restarts / free-plan sleep / expired databases) ----------
# Every change is saved as one JSON file on a branch of a PRIVATE GitHub repo using a token.
# On startup, if the database is empty, the data is restored from that file.
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GH_REPO = os.environ.get("GITHUB_REPO", "")          # e.g. "YourName/jolly-data" (use a PRIVATE repo)
GH_BRANCH = os.environ.get("GITHUB_BRANCH", "jolly-data")
GH_PATH = os.environ.get("GITHUB_DATA_PATH", "jolly-data.json")
GH_API = os.environ.get("GITHUB_API", "https://api.github.com")
GH_ON = bool(GH_TOKEN and GH_REPO)
GH_POLL = max(5, int(os.environ.get("GITHUB_POLL_SECONDS", "5")))        # how often to check GitHub for changes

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
    except urllib.error.URLError as e:
        return 0, {"message": f"cannot reach GitHub ({e.reason})"}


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
            "version": 2,
            "orders": [list(r) for r in db.q(
                "SELECT id, name, name_key, candy, day, created_at, status, color, phone, fulfilled_at, pickup, qty FROM orders ORDER BY id").fetchall()],
            "allowances": [list(r) for r in db.q(
                "SELECT name_key, display_name, daily_limit FROM allowances ORDER BY name_key").fetchall()],
            "settings": [list(r) for r in db.q("SELECT key, value FROM settings ORDER BY key").fetchall()],
            "sales": [list(r) for r in db.q(
                "SELECT id, order_id, day, name, item, color, pickup, cents, paid, note, qty FROM sales ORDER BY id").fetchall()],
            "staff_msgs": [list(r) for r in db.q(
                "SELECT id, sender, recipient, body, created_at FROM staff_msgs ORDER BY id").fetchall()],
            "logs": [list(r) for r in db.q("SELECT id, at, staff, action, detail FROM logs ORDER BY id").fetchall()],
            "push_subs": [list(r) for r in db.q("SELECT endpoint, phone, sub, created_at FROM push_subs ORDER BY endpoint").fetchall()],
            "notify": [list(r) for r in db.q("SELECT phone, email FROM notify ORDER BY phone").fetchall()],
            "messages": [list(r) for r in db.q(
                "SELECT id, phone, sender, body, created_at, seen FROM messages ORDER BY id").fetchall()],
            "accounts": [list(r) for r in db.q(
                "SELECT phone, name, name_key, created_at FROM accounts ORDER BY phone").fetchall()],
        }


def _valid(data):
    try:
        return (isinstance(data, dict)
                and all(len(r) in (7, 8, 10, 11, 12) for r in data.get("orders", []))
                and all(len(r) == 4 for r in data.get("accounts", []))
                and all(len(r) == 3 for r in data.get("allowances", []))
                and all(len(r) == 2 for r in data.get("settings", []))
                and all(len(r) == 6 for r in data.get("messages", []))
                and all(len(r) in (10, 11) for r in data.get("sales", []))
                and all(len(r) == 5 for r in data.get("staff_msgs", []))
                and all(len(r) == 5 for r in data.get("logs", []))
                and all(len(r) == 4 for r in data.get("push_subs", []))
                and all(len(r) == 2 for r in data.get("notify", [])))
    except TypeError:
        return False


def replace_all(data):
    """Replace the whole database with the contents of the backup file (all-or-nothing)."""
    with _write_lock, DB() as db:
        for t in ("orders", "allowances", "settings") + (("accounts",) if "accounts" in data else ()) + (("messages",) if "messages" in data else ()) \
                + (("sales",) if "sales" in data else ()) + (("staff_msgs",) if "staff_msgs" in data else ()) + (("logs",) if "logs" in data else ()) + (("push_subs",) if "push_subs" in data else ()) + (("notify",) if "notify" in data else ()):
            db.q(f"DELETE FROM {t}")
        for r in data.get("orders", []):
            r = list(r) + [""] * (11 - len(r))     # older backup files lack the color/phone/fulfilled_at/pickup columns
            if len(r) < 12:
                r.append(1)                        # ...and the quantity column
            db.q("INSERT INTO orders (id, name, name_key, candy, day, created_at, status, color, phone, fulfilled_at, pickup, qty) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", r)
        for r in data.get("accounts", []):
            db.q("INSERT INTO accounts (phone, name, name_key, created_at) VALUES (?,?,?,?)", r)
        for r in data.get("messages", []):
            db.q("INSERT INTO messages (id, phone, sender, body, created_at, seen) VALUES (?,?,?,?,?,?)", r)
        for r in data.get("sales", []):
            r = list(r) + ([1] if len(r) == 10 else [])
            db.q("INSERT INTO sales (id, order_id, day, name, item, color, pickup, cents, paid, note, qty) VALUES (?,?,?,?,?,?,?,?,?,?,?)", r)
        for r in data.get("staff_msgs", []):
            db.q("INSERT INTO staff_msgs (id, sender, recipient, body, created_at) VALUES (?,?,?,?,?)", r)
        for r in data.get("logs", []):
            db.q("INSERT INTO logs (id, at, staff, action, detail) VALUES (?,?,?,?,?)", r)
        for r in data.get("push_subs", []):
            db.q("INSERT INTO push_subs (endpoint, phone, sub, created_at) VALUES (?,?,?,?)", r)
        for r in data.get("notify", []):
            db.q("INSERT INTO notify (phone, email) VALUES (?,?)", r)
        for r in data.get("allowances", []):
            db.q("INSERT INTO allowances (name_key, display_name, daily_limit) VALUES (?,?,?)", r)
        for r in data.get("settings", []):
            db.q("INSERT INTO settings (key, value) VALUES (?,?)", r)
        rename_staff(db)
        merge_pieces(db)                           # backups from before quantities were stored have one row per piece
        if USE_PG:
            db.q("SELECT setval(pg_get_serial_sequence('orders','id'), COALESCE((SELECT MAX(id) FROM orders),0)+1, false)")
            db.q("SELECT setval(pg_get_serial_sequence('messages','id'), COALESCE((SELECT MAX(id) FROM messages),0)+1, false)")
            db.q("SELECT setval(pg_get_serial_sequence('sales','id'), COALESCE((SELECT MAX(id) FROM sales),0)+1, false)")
            for t_ in ("staff_msgs", "logs"):
                db.q(f"SELECT setval(pg_get_serial_sequence('{t_}','id'), COALESCE((SELECT MAX(id) FROM {t_}),0)+1, false)")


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
        code, repo = _gh("GET", "")
        if code == 200 and repo.get("private") is False and os.environ.get("ALLOW_PUBLIC_BACKUP") != "1":
            raise RuntimeError("Backup paused: the GitHub repo is PUBLIC and now holds phone numbers. "
                               "Make it private (repo Settings > Danger Zone > Change visibility).")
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
        why = (res or {}).get("message", "") if isinstance(res, dict) else ""
        hint = (" The token can read but not write: give it Contents: Read and write on the data repo."
                if code in (401, 403, 404) else "")
        raise RuntimeError(f"Saving backup failed ({code}{': ' + why if why else ''}).{hint}")


def _backup_worker():
    while True:
        _dirty.wait()
        time.sleep(2)            # batch rapid changes into one commit (saves land within ~5 seconds)
        try:
            with _push_lock:
                _dirty.clear()
                push_now()
        except Exception as e:
            backup_state["error"] = str(e)
            time.sleep(5)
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


def save_check():
    """Save to GitHub right now and report honestly. Returns '' when the data is safely backed up."""
    if not GH_ON:
        return (" WARNING: backup is OFF (no GITHUB_TOKEN / GITHUB_REPO), so this is only kept until the "
                "site restarts.")
    try:
        with _push_lock:
            _dirty.clear()
            push_now()
        return ""
    except Exception as e:
        backup_state["error"] = str(e)
        _dirty.set()
        return f" WARNING: NOT saved to GitHub yet, it will be lost if the site restarts. {e}"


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


def get_setting(db, key, default=""):
    row = db.q("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def _startup_rename():
    with DB() as _rdb:
        rename_staff(_rdb)


def put_setting(db, key, value):
    db.q("""INSERT INTO settings (key, value) VALUES (?,?)
            ON CONFLICT (key) DO UPDATE SET value=excluded.value""", (key, value))


def roster_list(db):
    return parse_roster(get_setting(db, "roster"))


def out_of_stock(db):
    return [c for c in get_setting(db, "out_of_stock").split(",") if c in COLORS and c != "Any"]


def get_menu(db):
    """[(name, cents or None)] - what customers can pick. Jolly Rancher is always first and can't be removed."""
    raw = get_setting(db, "menu")
    try:
        items = [(str(n), (int(c) if c is not None else None)) for n, c in json.loads(raw)] if raw else list(MENU)
    except (ValueError, TypeError):
        items = list(MENU)
    items = [(n, c) for n, c in items if n != DEFAULT_CANDY]
    return [(DEFAULT_CANDY, None)] + items


def save_menu(db, items):
    put_setting(db, "menu", json.dumps([[n, c] for n, c in items if n != DEFAULT_CANDY]))


_startup_rename()


def get_photos(db):
    """{item name: base64 JPEG} - photos the staff uploaded for menu items."""
    try:
        d = json.loads(get_setting(db, "photos") or "{}")
        return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except (ValueError, TypeError):
        return {}


def candies_manual_out(db):
    """Items staff marked out of stock by hand."""
    out = get_setting(db, "out_of_candy").split("|")
    return [n for n, _ in get_menu(db) if n in out]


def get_stock_counts(db):
    """{item: pieces left} for items whose stock is tracked and shown. Never for Jolly Ranchers."""
    v = _json_setting(db, "stock_counts", {})
    names = {n for n, _ in get_menu(db)}
    return {k: int(n) for k, n in v.items() if k in names and k != DEFAULT_CANDY and isinstance(n, (int, float))} if isinstance(v, dict) else {}


def candies_out(db):
    """Out of stock: marked by hand, or a tracked count that has run down to 0."""
    manual, counts = set(candies_manual_out(db)), get_stock_counts(db)
    return [n for n, _ in get_menu(db) if n in manual or counts.get(n) == 0]


def get_restocking(db):
    """{item or color name: {"eta": "YYYY-MM-DD" or ""}} for things staff marked as being restocked."""
    v = _json_setting(db, "restocking", {})
    return v if isinstance(v, dict) else {}


def blocklist(db):
    try:
        return json.loads(get_setting(db, "blocklist", "[]"))
    except ValueError:
        return []


def block_entry(text):
    """Admin typed a name, phone number or email. Returns (entry, error)."""
    text = norm(text)
    if "@" in text:
        v, err = clean_contact(text)
        return ({"t": "email", "v": v, "label": v}, None) if not err else (None, err)
    if len(re.sub(r"\D", "", text)) >= 7 or text.startswith("+"):
        v, err = clean_phone(text, strict=False)
        return ({"t": "phone", "v": v, "label": fmt_phone(v)}, None) if not err else (None, err)
    if not name_tokens(text):
        return None, "Enter a name, phone number or email."
    return {"t": "name", "v": name_key(text), "label": text}, None


def is_blocked(db, contact="", *names):
    for e in blocklist(db):
        if e["t"] in ("phone", "email") and contact and e["v"] == contact:
            return True
        if e["t"] == "name" and any(n and name_key(n) == e["v"] for n in names):
            return True
    return False


BLOCKED_MSG = "Sorry, this account can't be used to sign up or order. Please talk to Jacky."


# very small in-memory rate limiter (per IP) to blunt spam
_hits = {}


def rate_limited(bucket: str, max_hits: int, window: int, key=None) -> bool:
    now = time.time()
    k = (bucket, key or request.remote_addr)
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
    tok = session.get("csrf", "")
    if not tok or not hmac.compare_digest(sent, tok):
        abort(400)


def staff_password(name):
    """Each staff member can have their own password (env STAFF_PASSWORD_JACKY, ...); otherwise ADMIN_PASSWORD is used."""
    key = re.sub(r"[^A-Z0-9]", "", name.upper())          # "Mani 🐒" -> STAFF_PASSWORD_MANI
    return os.environ.get("STAFF_PASSWORD_" + key, "") or (os.environ.get("STAFF_PASSWORD_MANSACK", "") if key == "MANI" else "") or ADMIN_PASSWORD


def log_event(staff, action, detail=""):
    """Add a line to the activity log (never raises, so logging can't break a request)."""
    try:
        with _write_lock, DB() as db:
            db.q("INSERT INTO logs (at, staff, action, detail) VALUES (?,?,?,?)",
                 (datetime.now(TZ).isoformat(timespec="seconds"), staff, action[:80], detail[:300]))
            db.q("DELETE FROM logs WHERE id NOT IN (SELECT id FROM logs ORDER BY id DESC LIMIT 3000)")
        if GH_ON:
            _dirty.set()
    except Exception:
        pass


LOG_LABELS = {
    "/admin/restock": "Restock schedule", "/admin/restocking": "Restocking label changed", "/admin/stockcount": "Stock count changed", "/admin/suggestion": "Suggestion handled", "/admin/coupon": "Coupon changed", "/admin/payouts": "Payout split changed", "/admin/costs": "Candy cost changed", "/admin/expenses": "Expense", "/admin/shopping": "Shopping list",
    "/admin/order/": "Order changed", "/admin/stock": "Stock changed", "/admin/menu/add": "Menu item added/updated",
    "/admin/menu/remove": "Menu item removed", "/admin/photo": "Item photo changed", "/admin/schedule": "Schedule PDF changed", "/admin/roster": "Class list saved",
    "/admin/block": "Blocked someone", "/admin/unblock": "Unblocked someone", "/admin/account/add": "Account added",
    "/admin/account/delete": "Account removed", "/admin/limit": "Limit changed", "/admin/default": "Default limit changed",
    "/admin/sales/update": "Sales row edited", "/admin/sales/add": "Sales row added", "/admin/sales/delete": "Sales row deleted",
    "/admin/sales/grid": "Weekly sales cell edited", "/admin/backup/save": "Saved backup now", "/admin/logout": "Logged out",
    "/admin/chat/send": "Replied to a student", "/admin/team/send": "Staff chat message",
}
LOG_SKIP_FIELDS = {"csrf", "password", "body", "roster", "pdf", "ids", "data"}


@app.after_request
def _log_admin_action(resp):
    staff = getattr(g, "staff", None)
    if staff and request.method == "POST" and resp.status_code < 400 and request.path.startswith("/admin/") \
            and not request.path.startswith("/admin/push/") and request.path != "/admin/team/read":
        label = next((v for k, v in LOG_LABELS.items() if request.path.startswith(k)), request.path)
        bits = [f"{k}={v[:60]}" for k, v in request.form.items() if k not in LOG_SKIP_FIELDS and v]
        if request.path.startswith("/admin/order/"):
            bits.insert(0, "order #" + request.path.split("/")[3])
        if request.path == "/admin/chat/send":
            with DB() as db:
                row = db.q("SELECT name FROM accounts WHERE phone=?", (request.form.get("phone", ""),)).fetchone()
            bits = ["to " + (row[0] if row else "a student")]
        log_event(staff, label, ", ".join(bits))
    return resp


def admin_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not session.get("admin") or session.get("staff") not in STAFF:
            return redirect(url_for("admin_login"))
        g.staff = session["staff"]
        if request.method == "POST":
            check_csrf()
        return f(*a, **kw)
    return wrapper


# ---------- public ----------
@app.get("/")
def index():
    return render_template("index.html")


def current_account():
    if "acct_cache" not in g:
        phone = session.get("acct")
        row = None
        if phone:
            with DB() as db:
                row = db.q("SELECT phone, name FROM accounts WHERE phone=?", (phone,)).fetchone()
        g.acct_cache = {"phone": row[0], "name": row[1], "phone_fmt": fmt_phone(row[0])} if row else None
    return g.acct_cache


@app.context_processor
def inject_common():
    if request.endpoint in ("index", "order", "signin"):
        with DB() as db:
            out, has_pdf, cout = out_of_stock(db), bool(get_setting(db, "schedule_pdf")), candies_out(db)
            menu = get_menu(db)
            restocking = get_restocking(db)
            stock_counts = get_stock_counts(db)
    else:
        out, has_pdf, cout, menu, restocking, stock_counts = [], False, [], MENU, {}, {}
    photos = {}
    if request.endpoint in ("index", "order", "signin"):
        with DB() as db:
            photos = {k: len(v) for k, v in get_photos(db).items()}
    lb = leaderboard() if request.endpoint in ("index", "order", "signin") else []
    pop = popular_items() if request.endpoint in ("index", "order", "signin") else []
    acct = current_account() if request.endpoint in ("index", "order", "signin") else None
    mystats = my_stats(acct["phone"]) if acct else None
    myorders = my_orders(acct["phone"]) if acct else []
    return {"leaderboard": lb, "popular": pop, "mystats": mystats, "myorders": myorders, "photos": photos, "builtin": {n: product_img(n) for n, _ in menu if product_img(n)}, "bulk_tiers": BULK_TIERS, "max_qty": MAX_QTY, "free": ALL_FREE, "shop_menu": [(n, 0) for n, _ in menu] if ALL_FREE else list(menu), "colors": COLORS, "out": out, "has_pdf": has_pdf, "menu": menu, "candy_out": cout, "restocking": restocking, "stock_counts": stock_counts, "hours_text": HOURS_TEXT, "open_at": OPEN_AT, "close_at": CLOSE_AT, "tz_name": str(TZ),
            "all_out": all(c in out for c in COLORS if c != "Any"),
            "account": current_account() if request.endpoint in ("index", "order", "signin") else None}


def _finish_signin(phone, name):
    """Create the account if it doesn't exist yet, then sign this browser in."""
    with _write_lock, DB() as db:
        if not db.q("SELECT 1 FROM accounts WHERE phone=?", (phone,)).fetchone():
            db.q("INSERT INTO accounts (phone, name, name_key, created_at) VALUES (?,?,?,?)",
                 (phone, name, key_of(name), datetime.now(TZ).isoformat(timespec="seconds")))
            # an owner-set limit that was saved under this person's name moves over to their account
            legacy = db.q("SELECT daily_limit FROM allowances WHERE name_key=?", (key_of(name),)).fetchone()
            if legacy and not db.q("SELECT 1 FROM allowances WHERE name_key=?", (phone,)).fetchone():
                db.q("INSERT INTO allowances (name_key, display_name, daily_limit) VALUES (?,?,?)", (phone, name, legacy[0]))
                db.q("DELETE FROM allowances WHERE name_key=?", (key_of(name),))
    session["acct"] = phone
    session.permanent = True


@app.post("/account")
def signin():
    """Step 1: name + phone/email. Only people on the class list can create an account."""
    check_csrf()
    raw_name, raw_phone = norm(request.form.get("name", "")), request.form.get("phone", "")
    ctx = dict(name=raw_name, phone=raw_phone)
    if rate_limited("signin", 10, 300):
        return render_template("index.html", signin_error="Too many tries. Wait a few minutes.", **ctx), 429
    phone, perr = clean_contact(raw_phone, strict=False, allow_email=True)
    if perr:
        return render_template("index.html", signin_error=perr, **ctx), 400
    with DB() as db:
        row = db.q("SELECT name, name_key FROM accounts WHERE phone=?", (phone,)).fetchone()
        roster = roster_list(db)
        blocked = is_blocked(db, phone, raw_name, row[0] if row else "")
    if blocked:
        return render_template("index.html", signin_error=BLOCKED_MSG, **ctx), 403
    if row:
        listed, _ = match_roster(raw_name, [row[0]])
        if row[1] != key_of(raw_name) and not listed:
            return render_template(
                "index.html", signin_error="That phone number or email is already registered under a different name. "
                "Use the name you signed up with.", **ctx), 403
        name = row[0]
    else:
        if not roster:
            return render_template("index.html", signin_error="Sign-ups are closed right now. Please ask Jacky.", **ctx), 403
        name, why = match_roster(raw_name, roster)
        if not name:
            msg = ("That spelling fits more than one name on the class list. Type your full name exactly."
                   if why == "ambiguous" else
                   "Your name isn't on the class list, so you can't make an account. Check the spelling, "
                   "or ask Jacky to add you.")
            return render_template("index.html", signin_error=msg, **ctx), 403
        with DB() as db:
            if is_blocked(db, phone, name):
                return render_template("index.html", signin_error=BLOCKED_MSG, **ctx), 403
            taken = db.q("SELECT 1 FROM accounts WHERE name_key=? AND phone<>?", (key_of(name), phone)).fetchone()
        if taken:
            return render_template("index.html", signin_error=f"{name} already has an account with a different "
                                   "phone number or email. Use that one, or ask Jacky to reset it.", **ctx), 403
    _finish_signin(phone, name)
    return redirect(url_for("index"))


@app.route("/signout", methods=["GET", "POST"])
def signout():
    """Always ends up back on the main page (even if opened as a plain link or the form token was stale)."""
    session.pop("acct", None)
    return redirect("/")


@app.get("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "favicon.ico", max_age=86400)



# ---------- alerts when an admin replies and the student isn't on the site ----------
try:
    from pywebpush import WebPushException, webpush
    from py_vapid import Vapid
    from cryptography.hazmat.primitives import serialization as _ser
    PUSH_OK = True
except Exception:                      # the site still runs; push alerts just stay off
    PUSH_OK = False

BREVO_KEY = os.environ.get("BREVO_API_KEY", "")
EMAIL_FROM = os.environ.get("EMAIL_FROM", "")                       # a sender address verified in Brevo
EMAIL_NAME = os.environ.get("EMAIL_FROM_NAME", "Jacky's Jolly Ranchers")
EMAIL_ON = bool(BREVO_KEY and EMAIL_FROM)
PUSH_CONTACT = os.environ.get("VAPID_CONTACT", EMAIL_FROM or "admin@example.com")
AWAY_AFTER = 25          # seconds without a chat poll = not looking at the site
EMAIL_GAP = 600          # at most one alert email per person per 10 minutes
_present, _last_email = {}, {}


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def vapid_keys():
    """(private, public) push keys. VAPID_PRIVATE_KEY / VAPID_PUBLIC_KEY env vars win; otherwise they are made
    once and kept in the database (so they ride along in the private GitHub backup)."""
    env_priv, env_pub = os.environ.get("VAPID_PRIVATE_KEY", ""), os.environ.get("VAPID_PUBLIC_KEY", "")
    if env_priv and env_pub:
        return env_priv, env_pub
    with _write_lock, DB() as db:
        priv, pub = get_setting(db, "vapid_private"), get_setting(db, "vapid_public")
        if not (priv and pub):
            v = Vapid()
            v.generate_keys()
            priv = _b64u(v.private_key.private_numbers().private_value.to_bytes(32, "big"))
            pub = _b64u(v.public_key.public_bytes(_ser.Encoding.X962, _ser.PublicFormat.UncompressedPoint))
            put_setting(db, "vapid_private", priv)
            put_setting(db, "vapid_public", pub)
    return priv, pub


def _send_push(phone, text, title="Staff replied", url="/", tag="chat"):
    if not PUSH_OK:
        return
    priv, _ = vapid_keys()
    with DB() as db:
        subs = db.q("SELECT endpoint, sub FROM push_subs WHERE phone=?", (phone,)).fetchall()
    payload = json.dumps({"title": title, "body": text[:140], "url": url, "tag": tag})
    for endpoint, sub in subs:
        try:
            webpush(json.loads(sub), payload, vapid_private_key=priv, vapid_claims={"sub": "mailto:" + PUSH_CONTACT}, ttl=86400)
        except WebPushException as e:
            if getattr(e.response, "status_code", 0) in (404, 410):      # the phone/browser unsubscribed
                with _write_lock, DB() as db:
                    db.q("DELETE FROM push_subs WHERE endpoint=?", (endpoint,))
        except Exception:
            pass


def notify_staff(title, text, url="/admin", tag="staff", only=None, exclude=None):
    """Push-notify staff members' devices (everyone, or just `only`, never `exclude`)."""
    names = [n for n in (only or STAFF) if n != exclude]

    def work():
        for n in names:
            try:
                _send_push("staff:" + n, text, title=title, url=url, tag=tag)
            except Exception:
                pass
    if PUSH_OK and names:
        threading.Thread(target=work, daemon=True).start()


def _send_email(to, text, site):
    if not EMAIL_ON or time.time() - _last_email.get(to, 0) < EMAIL_GAP:
        return
    _last_email[to] = time.time()
    body = {"sender": {"name": EMAIL_NAME, "email": EMAIL_FROM}, "to": [{"email": to}],
            "subject": "Staff replied to your message",
            "textContent": f"Staff wrote:\n\n{text[:500]}\n\nReply on the site: {site}\n"}
    req = urllib.request.Request(BREVO_API, data=json.dumps(body).encode(), method="POST", headers={
        "api-key": BREVO_KEY, "content-type": "application/json", "accept": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception:
        _last_email.pop(to, None)


BREVO_API = os.environ.get("BREVO_API_URL", "https://api.brevo.com/v3/smtp/email")


def alert_async(phone, text, site):
    """Tell the student about an admin reply, unless they're looking at the site right now."""
    if time.time() - _present.get(phone, 0) < AWAY_AFTER:
        return

    def work():
        try:
            _send_push(phone, text)
            with DB() as db:
                row = db.q("SELECT email FROM notify WHERE phone=?", (phone,)).fetchone()
            to = phone if "@" in phone else (row[0] if row else "")
            if to:
                _send_email(to, text, site)
        except Exception:
            pass
    threading.Thread(target=work, daemon=True).start()


@app.get("/sw.js")
def service_worker():
    resp = send_file(os.path.join(app.static_folder, "sw.js"), mimetype="text/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/manifest.webmanifest")
def manifest():
    return jsonify(name="Jacky's Jolly Ranchers", short_name="Jolly Ranchers", start_url="/", display="standalone",
                   background_color="#ffffff", theme_color="#e5484d",
                   icons=[{"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                          {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"}])


@app.get("/notify/status")
def notify_status():
    acct = current_account()
    if not acct:
        abort(403)
    with DB() as db:
        row = db.q("SELECT email FROM notify WHERE phone=?", (acct["phone"],)).fetchone()
        n = db.q("SELECT COUNT(*) FROM push_subs WHERE phone=?", (acct["phone"],)).fetchone()[0]
    is_email = "@" in acct["phone"]
    return jsonify(push=PUSH_OK, devices=n, email_on=EMAIL_ON, account_email=acct["phone"] if is_email else "",
                   email=row[0] if row else "", key=vapid_keys()[1] if PUSH_OK else "")


@app.post("/push/subscribe")
def push_subscribe():
    check_csrf()
    acct = current_account()
    if not acct or not PUSH_OK:
        abort(403)
    sub = request.get_json(silent=True) or {}
    ok = (isinstance(sub.get("endpoint"), str) and sub["endpoint"].startswith("https://") and len(sub["endpoint"]) < 800
          and isinstance(sub.get("keys"), dict) and sub["keys"].get("p256dh") and sub["keys"].get("auth"))
    if not ok:
        return jsonify(error="Bad subscription."), 400
    clean = {"endpoint": sub["endpoint"], "keys": {"p256dh": str(sub["keys"]["p256dh"])[:200], "auth": str(sub["keys"]["auth"])[:100]}}
    with _write_lock, DB() as db:
        db.q("""INSERT INTO push_subs (endpoint, phone, sub, created_at) VALUES (?,?,?,?)
                ON CONFLICT (endpoint) DO UPDATE SET phone=excluded.phone, sub=excluded.sub""",
             (clean["endpoint"], acct["phone"], json.dumps(clean), datetime.now(TZ).isoformat(timespec="seconds")))
        n = db.q("DELETE FROM push_subs WHERE phone=? AND endpoint NOT IN "
                 "(SELECT endpoint FROM push_subs WHERE phone=? ORDER BY created_at DESC LIMIT 5)", (acct["phone"], acct["phone"]))
    return jsonify(ok=True)


@app.post("/push/unsubscribe")
def push_unsubscribe():
    check_csrf()
    acct = current_account()
    if not acct:
        abort(403)
    endpoint = (request.get_json(silent=True) or {}).get("endpoint", "")
    with _write_lock, DB() as db:
        db.q("DELETE FROM push_subs WHERE phone=? AND endpoint=?", (acct["phone"], endpoint))
    return jsonify(ok=True)


@app.post("/notify/email")
def notify_email():
    check_csrf()
    acct = current_account()
    if not acct:
        abort(403)
    raw = norm(request.form.get("email", ""))
    with _write_lock, DB() as db:
        if not raw:
            db.q("DELETE FROM notify WHERE phone=?", (acct["phone"],))
            return jsonify(email="")
        email, err = clean_contact(raw)
        if err or "@" not in (email or ""):
            return jsonify(error="That email address doesn't look valid."), 400
        db.q("""INSERT INTO notify (phone, email) VALUES (?,?)
                ON CONFLICT (phone) DO UPDATE SET email=excluded.email""", (acct["phone"], email))
    return jsonify(email=email)


# ---------- chat: each account has one private thread with the admins ----------
MAX_MSG, KEEP_MSGS, KEEP_DAYS = 500, 200, 30


def _msgs(db, phone):
    return [dict(id=r[0], sender=r[1].split(":")[0], staff=(r[1].split(":", 1)[1] if ":" in r[1] else ""), body=r[2], at=r[3]) for r in db.q(
        "SELECT id, sender, body, created_at FROM messages WHERE phone=? ORDER BY id DESC LIMIT 100", (phone,)).fetchall()][::-1]


def _add_message(db, phone, sender, body):
    now = datetime.now(TZ)
    db.q("INSERT INTO messages (phone, sender, body, created_at) VALUES (?,?,?,?)",
         (phone, sender, body, now.isoformat(timespec="seconds")))
    db.q("DELETE FROM messages WHERE phone=? AND id NOT IN "
         "(SELECT id FROM messages WHERE phone=? ORDER BY id DESC LIMIT ?)", (phone, phone, KEEP_MSGS))
    db.q("DELETE FROM messages WHERE created_at < ?", ((now - timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds"),))


@app.get("/chat")
def chat_get():
    acct = current_account()
    if not acct:
        abort(403)
    _present[acct["phone"]] = time.time()            # page is open and visible: no alerts needed right now
    with DB() as db:
        if request.args.get("open") != "1":          # cheap poll: just the unread count
            n = db.q("SELECT COUNT(*) FROM messages WHERE phone=? AND sender LIKE 'admin%' AND seen=0", (acct["phone"],)).fetchone()[0]
            return jsonify(unread=n)
        db.q("UPDATE messages SET seen=1 WHERE phone=? AND sender LIKE 'admin%' AND seen=0", (acct["phone"],))
        return jsonify(unread=0, messages=_msgs(db, acct["phone"]))


@app.post("/chat/send")
def chat_send():
    check_csrf()
    acct = current_account()
    if not acct:
        abort(403)
    body = norm(request.form.get("body", ""))
    if not body:
        return jsonify(error="Type a message first."), 400
    if len(body) > MAX_MSG:
        return jsonify(error=f"Too long (max {MAX_MSG} characters)."), 400
    if rate_limited("chat", 20, 60, key=acct["phone"]):
        return jsonify(error="Slow down a little."), 429
    with _write_lock, DB() as db:
        if is_blocked(db, acct["phone"], acct["name"]):
            return jsonify(error=BLOCKED_MSG), 403
        _add_message(db, acct["phone"], "user", body)
        out = jsonify(messages=_msgs(db, acct["phone"]))
    notify_staff("Message from " + acct["name"], body, url="/admin", tag="student-chat")
    return out


@app.get("/admin/chat")
@admin_required
def admin_chat_threads():
    """Every account, with unread counts; people who have chatted come first."""
    with DB() as db:
        rows = db.q("""SELECT c.phone, c.name,
                       (SELECT COUNT(*) FROM messages m WHERE m.phone=c.phone AND m.sender='user' AND m.seen=0),
                       (SELECT MAX(m.id) FROM messages m WHERE m.phone=c.phone),
                       (SELECT m.body FROM messages m WHERE m.phone=c.phone ORDER BY m.id DESC LIMIT 1)
                       FROM accounts c""").fetchall()
    rows.sort(key=lambda r: (-(r[2] > 0), -(r[3] or 0), r[1].casefold()))
    return jsonify(threads=[dict(phone=r[0], name=r[1], unread=r[2], last=(r[4] or "")[:60]) for r in rows],
                   unread=sum(r[2] for r in rows))


@app.get("/admin/chat/thread")
@admin_required
def admin_chat_thread():
    phone = request.args.get("phone", "")
    with DB() as db:
        if not db.q("SELECT 1 FROM accounts WHERE phone=?", (phone,)).fetchone():
            abort(404)
        db.q("UPDATE messages SET seen=1 WHERE phone=? AND sender='user' AND seen=0", (phone,))
        return jsonify(messages=_msgs(db, phone))


@app.post("/admin/chat/send")
@admin_required
def admin_chat_send():
    phone, body = request.form.get("phone", ""), norm(request.form.get("body", ""))
    if not body or len(body) > MAX_MSG:
        return jsonify(error=f"Message must be 1-{MAX_MSG} characters."), 400
    with _write_lock, DB() as db:
        if not db.q("SELECT 1 FROM accounts WHERE phone=?", (phone,)).fetchone():
            abort(404)
        _add_message(db, phone, "admin:" + g.staff, body)
        out = jsonify(messages=_msgs(db, phone))
    alert_async(phone, body, request.host_url)
    return out


@app.get("/schedule.pdf")
def schedule_pdf():
    if not (current_account() or session.get("admin")):
        abort(403)
    with DB() as db:
        data = get_setting(db, "schedule_pdf")
    if not data:
        abort(404)
    resp = Response(base64.b64decode(data), mimetype="application/pdf")
    resp.headers["Content-Disposition"] = 'inline; filename="schedule.pdf"'
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@app.post("/order")
def order():
    check_csrf()
    acct = current_account()
    if not acct:
        return render_template("index.html", signin_error="Please create an account or sign in first."), 401
    pickup = norm(request.form.get("pickup", ""))
    pickup_at = request.form.get("pickup_at", "").strip()[:10]
    # lines: either a cart (JSON list from the page) or the single item in the form
    raw_lines = None
    if request.form.get("cart"):
        try:
            raw_lines = json.loads(request.form["cart"])
        except ValueError:
            raw_lines = None
        if not isinstance(raw_lines, list) or not raw_lines or len(raw_lines) > 12 \
                or not all(isinstance(x, dict) for x in raw_lines):
            return render_template("index.html", error="Your cart couldn't be read. Please try again.", pickup=pickup), 400
    else:
        raw_lines = [dict(candy=request.form.get("candy", DEFAULT_CANDY), color=request.form.get("color", "Any"),
                          other=request.form.get("other", ""), qty=request.form.get("qty", "1"))]
    first = raw_lines[0]
    if len(raw_lines) > 1:
        return render_template("index.html", error="You can only order 1 item per order.", pickup=pickup), 400
    if norm(str(first.get("other", ""))):
        return render_template("index.html", error="Custom candy isn't available. Please pick something from the shop.", pickup=pickup), 400
    ctx = dict(other=norm(str(first.get("other", ""))), pickup=pickup, pickup_at=pickup_at)
    with DB() as db:
        prices = dict(get_menu(db))
    lines = []                                       # (candy, color, other?, qty, base cents)
    for x in raw_lines:
        try:
            qty = int(str(x.get("qty", "1")) or "1")
        except ValueError:
            qty = 0
        if not 1 <= qty <= MAX_QTY:
            return render_template("index.html", error="You can only order 1 item per order.", **ctx), 400
        other = norm(str(x.get("other", "")))
        choice = str(x.get("candy", DEFAULT_CANDY))
        choice = choice if choice in prices else DEFAULT_CANDY
        candy = other or choice
        color = str(x.get("color", "Any"))
        color = "" if (other or choice != DEFAULT_CANDY) else (color if color in COLORS else "Any")
        if len(candy) > 40:
            return render_template("index.html", error="Candy name is too long (max 40 characters).", **ctx), 400
        base = 0 if ALL_FREE else 300 if other else 10 if color == "Any" else 25 if color else (prices.get(candy) or 0)
        lines.append((candy, color, bool(other), choice, qty, base))
    pieces = sum(l[4] for l in lines)
    if pieces > MAX_QTY:
        return render_template("index.html", error="You can only order 1 item per order.", **ctx), 400
    if not pickup:
        return render_template("index.html", error="Please say where to collect your candy (lunch, a break, or a class with Jacky).", **ctx), 400
    if len(pickup) > 80:
        return render_template("index.html", error="Where to collect is too long (max 80 characters).", **ctx), 400
    if pickup_at:
        try:
            when = datetime.strptime(pickup_at, "%Y-%m-%d").date()
        except ValueError:
            return render_template("index.html", error="That pickup date doesn't look right. Please pick it again.", **ctx), 400
        now_ = datetime.now(TZ).date()
        if when < now_:
            return render_template("index.html", error="That pickup date has already passed. Pick today or a later day.", **ctx), 400
        if when > now_ + timedelta(days=60):
            return render_template("index.html", error="Pick a pickup date within the next 60 days.", **ctx), 400
        pickup = f"{when.strftime('%a %b')} {when.day} - {pickup}"
    if rate_limited("order", 15, 60):
        return render_template("index.html", error="Slow down a little and try again in a minute.", **ctx), 429

    day, phone, name = today(), acct["phone"], acct["name"]
    pct = bulk_percent(pieces)                        # the bulk charge depends on the size of the whole order
    with _write_lock, DB() as db:
        if is_blocked(db, phone, name):
            return render_template("index.html", error=BLOCKED_MSG, **ctx), 403
        used_today = db.q("SELECT COUNT(DISTINCT created_at) FROM orders WHERE phone=? AND day=?", (phone, day)).fetchone()[0]
        if used_today >= limit_for(db, phone):
            return render_template("index.html", error="You've already ordered today. It's 1 order per day, so come back tomorrow! "
                                   "If you cancel today's order in My orders you can order again.", **ctx), 429
        out, cout = out_of_stock(db), candies_out(db)
        for candy, color, is_other, choice, qty, base in lines:
            if not is_other and choice in cout:
                return render_template("index.html", error=f"Sorry, {choice} is out of stock right now. Pick something else.", **ctx), 409
            if color and color != "Any" and color in out:
                return render_template("index.html", error=f"Sorry, {color} Jolly Ranchers are out of stock. Pick another color.", **ctx), 409
            if color == "Any" and all(c in out for c in COLORS if c != "Any"):
                return render_template("index.html", error="Sorry, all Jolly Rancher colors are out of stock right now.", **ctx), 409
        counts = get_stock_counts(db)
        wanted = {}
        for candy, color, is_other, choice, qty, base in lines:
            if not is_other and choice in counts:
                wanted[choice] = wanted.get(choice, 0) + qty
        for choice, n in wanted.items():
            if n > counts[choice]:
                return render_template("index.html", error=f"Sorry, only {counts[choice]} {choice} left. Lower the quantity and try again.", **ctx), 409
        stamp = datetime.now(TZ).isoformat(timespec="seconds")
        line_totals = [round5(base * qty * (100 + pct) / 100) for candy, color, is_other, choice, qty, base in lines]   # after the bulk charge, in 5-cent steps
        subtotal = sum(line_totals)
        coupon, discount = None, 0
        code = "" if ALL_FREE else re.sub(r"[^A-Z0-9\-]", "", request.form.get("coupon", "").upper())
        if code:
            items = get_coupons(db)
            coupon = next((x for x in items if x["code"] == code), None)
            prob = "That coupon code isn't valid." if not coupon else coupon_problem(coupon, day, phone)
            if prob:
                return render_template("index.html", error=prob + " Remove it from your cart or try another code.", **ctx), 400
            discount = coupon_discount(coupon, subtotal)
            # spread the discount over the lines in proportion to what each costs (the last line takes the rounding)
            left = discount
            for i in range(len(line_totals)):
                cut = left if i == len(line_totals) - 1 else round5(discount * line_totals[i] / subtotal) if subtotal else 0
                cut = min(cut, line_totals[i], left)
                line_totals[i] -= cut
                left -= cut
            for x in items:
                if x["code"] == code:
                    x["used"] += 1
                    x["used_by"] = x.get("used_by", []) + [phone]
            save_coupons(db, items)
        total, labels = sum(line_totals), []
        if wanted:                                   # take what was ordered off the shown stock
            for choice, n in wanted.items():
                counts[choice] -= n
            put_setting(db, "stock_counts", json.dumps(counts))
        for (candy, color, is_other, choice, qty, base), line_cents in zip(lines, line_totals):
            label = candy if not color else f"{candy} ({color if color != 'Any' else 'any color'})"
            labels.append(f"{qty} × {label}" if (qty > 1 or len(lines) > 1) else label)
            # one order row and one sales row per line, with the quantity stored on it
            db.q("INSERT INTO orders (name, name_key, candy, color, phone, day, created_at, pickup, qty) VALUES (?,?,?,?,?,?,?,?,?)",
                 (name, key_of(name), candy, color, phone, day, stamp, pickup, qty))
            oid = db.q("SELECT MAX(id) FROM orders").fetchone()[0]
            db.q("INSERT INTO sales (order_id, day, name, item, color, pickup, cents, qty, note) VALUES (?,?,?,?,?,?,?,?,?)",
                 (oid, day, name, candy, "" if color == "Any" else color, pickup, line_cents, qty, f"coupon {code}" if code else ""))
    summary = ", ".join(labels)
    log_event("(customer)", "Order placed", f"{name}: {summary}, ${total / 100:.2f}" + (f" (coupon {code}, -${discount / 100:.2f})" if discount else ""))
    _lb_cache["t"] = 0
    notify_staff("New order", f"{name}: {summary}" + (f" · {pickup}" if pickup else ""), tag="order")
    price_text = "nothing" if ALL_FREE else f"${total / 100:.2f}" if total >= 100 else f"{total} cents"
    why = f"{pieces} piece{'s' if pieces != 1 else ''}" + (f", includes a {pct}% bulk charge" if pct else "")
    if len(lines) == 1 and lines[0][4] == 1 and not pct:
        c0 = lines[0]
        why = "custom candy" if c0[2] else "any color" if c0[1] == "Any" else "you chose a color" if c0[1] else c0[0]
    if ALL_FREE:
        why = "it's free"
    if discount:
        why += f", coupon {code} saved you ${discount / 100:.2f}"
    return render_template("index.html", success=name, candy=summary, price=total, price_text=price_text, price_why=why, free=ALL_FREE)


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
        typed = request.form.get("username", "").strip().casefold()
        user = next((n for n in STAFF if typed in (n.casefold(), n.split()[0].casefold())), "")
        if typed == "mansack":
            user = STAFF[-1]
        want = staff_password(user) if user else ""
        if user and want and hmac.compare_digest(pw.encode(), want.encode()):
            session["admin"] = True
            session["staff"] = user
            session.permanent = True
            log_event(user, "Logged in")
            return redirect(url_for("admin", welcome=1))
        log_event(user or "?", "Failed login", f"username tried: {request.form.get('username', '')[:30]}")
        return render_template("login.html", error="Wrong username or password.", staff=STAFF), 401
    if not ADMIN_PASSWORD and not any(staff_password(n) for n in STAFF):
        return render_template("login.html", error="ADMIN_PASSWORD is not set on the server.", staff=STAFF), 500
    return render_template("login.html", staff=STAFF)


@app.post("/admin/logout")
@admin_required
def admin_logout():
    session.pop("admin", None)
    session.pop("csrf", None)
    return redirect(url_for("index"))


def _hidden(status, fulfilled_at):
    """Fulfilled orders drop off the admin list FULFILLED_TTL seconds after they were marked fulfilled."""
    if status != "done" or not fulfilled_at:
        return False
    try:
        return (datetime.now(TZ) - datetime.fromisoformat(fulfilled_at)).total_seconds() >= FULFILLED_TTL
    except ValueError:
        return False


def _group_orders(rows):
    """Pieces ordered together (same person, item, time, status) show as ONE order with a quantity."""
    groups = {}
    for r in rows:
        key = (r[7], r[5], r[6], r[9], r[2], r[3], r[8])
        g_ = groups.get(key)
        if g_:
            g_["ids"].append(r[0])
            g_["qty"] += r[10]
        else:
            groups[key] = dict(id=r[0], ids=[r[0]], qty=r[10], name=r[1], created_at=r[2], status=r[3], day=r[4], candy=r[5],
                               color=r[6], phone=fmt_phone(r[7]), fulfilled_at=r[8], pickup=r[9])
    return list(groups.values())


def _ids_arg(oid):
    """The order id from the URL, plus any others in the same grouped order (form field ids='1,2,3')."""
    ids = {oid}
    for part in request.form.get("ids", "").split(",")[:MAX_IDS]:
        if part.strip().isdigit():
            ids.add(int(part))
    return sorted(ids)


def load_admin_data():
    day = today()
    with DB() as db:
        rows = db.q("SELECT id, name, created_at, status, day, candy, color, phone, fulfilled_at, pickup, qty "
                    "FROM orders ORDER BY id DESC LIMIT 500").fetchall()
        allow = db.q("""SELECT a.name_key, a.display_name, a.daily_limit,
                        (SELECT COALESCE(SUM(o.qty), 0) FROM orders o WHERE o.day=? AND
                           (o.phone=a.name_key OR (o.phone='' AND o.name_key=a.name_key)))
                        FROM allowances a ORDER BY a.display_name""", (day,)).fetchall()
        accts = db.q("""SELECT c.phone, c.name, c.created_at,
                        (SELECT COALESCE(SUM(o.qty), 0) FROM orders o WHERE o.phone=c.phone AND o.day=?)
                        FROM accounts c ORDER BY c.created_at DESC LIMIT 500""", (day,)).fetchall()
        dl = default_limit(db)
        out, blocks, cout = out_of_stock(db), blocklist(db), candies_out(db)
        menu = get_menu(db)
        photos = get_photos(db)
        roster_n, has_pdf = len(roster_list(db)), bool(get_setting(db, "schedule_pdf"))
        blocked_accts = {r[0] for r in accts if is_blocked(db, r[0], r[1])}
        restocking = get_restocking(db)
        stock_counts = get_stock_counts(db)
        today_count = db.q("SELECT COALESCE(SUM(qty), 0) FROM orders WHERE day=?", (day,)).fetchone()[0]
    return {
        "day": day, "default_limit": dl, "today_count": today_count,
        "backup": backup_text(), "roster_n": roster_n, "has_pdf": has_pdf,
        "stock": [dict(color=c, out=c in out, restock=restocking.get(c)) for c in COLORS if c != "Any"],
        "candy_stock": [dict(candy=n, out=n in cout, restock=restocking.get(n), count=stock_counts.get(n), trackable=n != DEFAULT_CANDY) for n, _ in menu],
        "menu": [dict(name=n, cents=c, photo=n in photos, builtin=product_img(n)) for n, c in menu],
        "blocks": [dict(i=i, type=b["t"], label=b["label"]) for i, b in enumerate(blocks)],
        "orders": _group_orders([r for r in rows if not _hidden(r[3], r[8])]),
        "allowances": [dict(key=r[0], name=r[1], limit=r[2], used=r[3],
                            phone=fmt_phone(r[0]) if (r[0].isdigit() or r[0].startswith("+")) else "")
                       for r in allow],
        "accounts": [dict(phone=r[0], phone_fmt=fmt_phone(r[0]), name=r[1], created_at=r[2], today=r[3],
                          blocked=r[0] in blocked_accts) for r in accts],
    }


@app.get("/admin")
@admin_required
def admin():
    with DB() as db:
        roster_text = get_setting(db, "roster")
    return render_template("admin.html", roster_text=roster_text, staff=g.staff, staff_list=STAFF, **load_admin_data())


@app.get("/admin/data")
@admin_required
def admin_data():
    return jsonify(load_admin_data())


def resolve_person(db, text):
    """Admin typed a name or a phone number. Returns (limit_key, display_name, error)."""
    text = norm(text)
    if "@" in text or len(re.sub(r"\D", "", text)) >= 7 or text.startswith("+"):
        phone, err = clean_contact(text, strict=False)
        if err:
            return None, None, err
        row = db.q("SELECT name FROM accounts WHERE phone=?", (phone,)).fetchone()
        return phone, (row[0] if row else fmt_phone(phone)), None
    rows = db.q("SELECT phone, name FROM accounts WHERE name_key=?", (key_of(text),)).fetchall()
    if len(rows) == 1:
        return rows[0][0], rows[0][1], None
    if len(rows) > 1:
        return None, None, f"More than one account is named {text}. Enter their phone number or email instead."
    return None, None, f"No account named {text}. Enter their phone number instead."


@app.post("/admin/limit")
@admin_required
def admin_set_limit():
    try:
        limit = int(request.form.get("limit", ""))
    except ValueError:
        limit = -1
    if not norm(request.form.get("name", "")) or not (0 <= limit <= 100):
        flash("Enter a name or phone number and a daily limit between 0 and 100.", "err")
        return redirect(url_for("admin"))
    with _write_lock, DB() as db:
        key, name, err = resolve_person(db, request.form.get("name", ""))
        if err:
            flash(err, "err")
            return redirect(url_for("admin"))
        db.q("""INSERT INTO allowances (name_key, display_name, daily_limit) VALUES (?,?,?)
                ON CONFLICT (name_key) DO UPDATE SET daily_limit=excluded.daily_limit,
                display_name=excluded.display_name""", (key, name, limit))
    flash(f"{name} can now order {limit} per day.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/account/add")
@admin_required
def admin_add_account():
    """Owner adds an account by hand (skips the real-name checks, e.g. for names the checks reject)."""
    name = norm(request.form.get("name", ""))
    phone, err = clean_contact(request.form.get("phone", ""), strict=False)
    if err or not (1 < len(name) <= 40):
        flash(err or "Enter a name (2 to 40 characters).", "err")
        return redirect(url_for("admin"))
    with _write_lock, DB() as db:
        db.q("""INSERT INTO accounts (phone, name, name_key, created_at) VALUES (?,?,?,?)
                ON CONFLICT (phone) DO UPDATE SET name=excluded.name, name_key=excluded.name_key""",
             (phone, name, key_of(name), datetime.now(TZ).isoformat(timespec="seconds")))
    flash(f"Account saved for {name} ({fmt_phone(phone)}).", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/account/delete")
@admin_required
def admin_del_account():
    with _write_lock, DB() as db:
        ph = request.form.get("phone", "")
        db.q("DELETE FROM accounts WHERE phone=?", (ph,))
        for t in ("push_subs", "notify", "messages"):
            db.q(f"DELETE FROM {t} WHERE phone=?", (ph,))
    flash("Account removed. They can sign up again; their past orders are kept.", "ok")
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


@app.post("/admin/roster")
@admin_required
def admin_roster():
    text = request.form.get("roster", "")
    names = parse_roster(text)
    if len(text) > 100_000:
        flash("That list is too long.", "err")
        return redirect(url_for("admin"))
    with _write_lock, DB() as db:
        put_setting(db, "roster", "\n".join(names))
    w = save_check()
    flash(f"Class list saved: {len(names)} names. Only these people can create accounts "
          "(existing accounts keep working)." + (w or " Backed up to GitHub."), "err" if w else "ok")
    return redirect(url_for("admin"))


@app.post("/admin/stock")
@admin_required
def admin_stock():
    color, candy = request.form.get("color", ""), request.form.get("candy", "")
    make_out = request.form.get("out") == "1"
    if candy:                                   # a whole candy type (Rockets, Aero, ...)
        with _write_lock, DB() as db:
            names = [n for n, _ in get_menu(db)]
            if candy not in names:
                abort(400)
            cur = set(candies_manual_out(db))
            (cur.add if make_out else cur.discard)(candy)
            put_setting(db, "out_of_candy", "|".join(c for c in names if c in cur))
            if not make_out:
                _set_restocking(db, candy, None)
                counts = get_stock_counts(db)
                if counts.get(candy) == 0:          # back in stock by hand: stop tracking the 0
                    counts.pop(candy)
                    put_setting(db, "stock_counts", json.dumps(counts))
        flash(f"{candy} is now {'OUT OF STOCK' if make_out else 'back in stock'}.", "ok")
        return redirect(url_for("admin"))
    if color not in COLORS or color == "Any":
        abort(400)
    with _write_lock, DB() as db:
        cur = set(out_of_stock(db))
        (cur.add if make_out else cur.discard)(color)
        put_setting(db, "out_of_stock", ",".join(c for c in COLORS if c in cur))
        if not make_out:
            _set_restocking(db, color, None)
    flash(f"{color} is now {'OUT OF STOCK' if make_out else 'back in stock'}.", "ok")
    return redirect(url_for("admin"))


def _set_restocking(db, key, eta):
    """eta None = clear; "" = restocking soon (no date); "YYYY-MM-DD" = back on that day."""
    cur = get_restocking(db)
    if eta is None:
        cur.pop(key, None)
    else:
        cur[key] = {"eta": eta}
    put_setting(db, "restocking", json.dumps(cur))


@app.post("/admin/stockcount")
@admin_required
def admin_stockcount():
    """Show how many are left of an item (not Jolly Ranchers). Empty clears it."""
    candy, raw = request.form.get("candy", ""), request.form.get("count", "").strip()
    with _write_lock, DB() as db:
        if candy == DEFAULT_CANDY or candy not in {n for n, _ in get_menu(db)}:
            return jsonify(error="Stock can't be shown for that item."), 400
        counts = get_stock_counts(db)
        if raw == "":
            counts.pop(candy, None)
        else:
            if not raw.isdigit() or int(raw) > 9999:
                return jsonify(error="Enter a whole number from 0 to 9999."), 400
            counts[candy] = int(raw)
            if int(raw) > 0:
                _set_restocking(db, candy, None)     # it's here again
        put_setting(db, "stock_counts", json.dumps(counts))
    return jsonify(ok=True)


@app.post("/admin/restocking")
@admin_required
def admin_restocking():
    key = request.form.get("key", "")
    with _write_lock, DB() as db:
        valid = {n for n, _ in get_menu(db)} | {c for c in COLORS if c != "Any"}
        if key not in valid:
            return jsonify(error="Unknown item."), 400
        if request.form.get("on") != "1":
            _set_restocking(db, key, None)
            return jsonify(ok=True)
        eta = request.form.get("eta", "").strip()
        if eta and not DAY_RE.match(eta):
            return jsonify(error="Pick a valid date, or leave it empty for 'soon'."), 400
        _set_restocking(db, key, eta)
    return jsonify(ok=True)


# ---------- sales sheet (editable) ----------
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SALE_COLS = ("name", "item", "color", "pickup", "note")


def _money_cents(text):
    """Like _price_cents but 0 is allowed (free / comped) and the cap is $1000."""
    t = str(text).strip().lower().replace("$", "").replace(",", "").replace(" ", "")
    try:
        if t.endswith("cents"):
            v = int(t[:-5])
        elif t.endswith("c") and "." not in t:
            v = int(t[:-1])
        else:
            v = int(round(float(t or "0") * 100))
    except ValueError:
        return None
    return v if 0 <= v <= 100000 else None


def sync_sales(db, day):
    """Make sure every order of that day has a sale row (older orders, or orders from before this feature)."""
    rows = db.q("""SELECT o.id, o.name, o.candy, o.color, o.pickup, o.qty FROM orders o
                   WHERE o.day=? AND NOT EXISTS (SELECT 1 FROM sales s WHERE s.order_id=o.id) ORDER BY o.id""", (day,)).fetchall()
    if not rows:
        return
    prices = dict(get_menu(db))
    for oid, name, candy, color, pickup, qty in rows:
        if candy in prices and candy != DEFAULT_CANDY:
            cents = prices[candy] or 0
        elif candy == DEFAULT_CANDY:
            cents = 10 if color in ("", "Any") else 25
        else:
            cents = 300
        db.q("INSERT INTO sales (order_id, day, name, item, color, pickup, cents, qty) VALUES (?,?,?,?,?,?,?,?)",
             (oid, day, name, candy, "" if color == "Any" else color, pickup, cents * qty, qty))


def _sales_rows(db, day):
    return [dict(id=r[0], day=r[1], name=r[2], item=r[3], color=r[4], pickup=r[5], cents=r[6], paid=bool(r[7]), note=r[8], qty=r[9])
            for r in db.q("SELECT id, day, name, item, color, pickup, cents, paid, note, qty FROM sales "
                          + ("" if day == "all" else "WHERE day=? ") + "ORDER BY day, id", (() if day == "all" else (day,))).fetchall()]


def _day_arg():
    d = request.args.get("day", "") or today()
    return d if (d == "all" or DAY_RE.match(d)) else today()


@app.get("/admin/sales")
@admin_required
def admin_sales():
    day = _day_arg()
    with _write_lock, DB() as db:
        if day != "all":
            sync_sales(db, day)
        rows = _sales_rows(db, day)
    return jsonify(day=day, rows=rows, total=sum(r["cents"] for r in rows),
                   paid=sum(r["cents"] for r in rows if r["paid"]))


@app.post("/admin/sales/update")
@admin_required
def admin_sales_update():
    f, field, val = request.form, request.form.get("field", ""), request.form.get("value", "")
    try:
        sid = int(f.get("id", ""))
    except ValueError:
        abort(400)
    if field in SALE_COLS:
        val = norm(val)[:80 if field != "note" else 200]
        col, arg = field, val
    elif field == "price":
        arg = _money_cents(val)
        if arg is None:
            return jsonify(error="Enter the total price for the row, like 1.50 (between 0 and $1000)."), 400
        col = "cents"
    elif field == "qty":
        if not val.strip().isdigit() or not 1 <= int(val) <= 9999:
            return jsonify(error="Amount must be a whole number from 1 to 9999."), 400
        col, arg = "qty", int(val)
    elif field == "paid":
        col, arg = "paid", 1 if val == "1" else 0
    elif field == "day":
        if not DAY_RE.match(val):
            return jsonify(error="Date must look like 2026-12-04."), 400
        col, arg = "day", val
    else:
        abort(400)
    with _write_lock, DB() as db:
        db.q(f"UPDATE sales SET {col}=? WHERE id=?", (arg, sid))
    return jsonify(ok=True)


@app.post("/admin/sales/add")
@admin_required
def admin_sales_add():
    day = request.form.get("day", "")
    day = day if DAY_RE.match(day) else today()
    with _write_lock, DB() as db:
        db.q("INSERT INTO sales (order_id, day) VALUES (0, ?)", (day,))
    return jsonify(ok=True)


@app.post("/admin/sales/delete")
@admin_required
def admin_sales_delete():
    try:
        sid = int(request.form.get("id", ""))
    except ValueError:
        abort(400)
    with _write_lock, DB() as db:
        db.q("DELETE FROM sales WHERE id=?", (sid,))
    return jsonify(ok=True)


def _csv_cell(v):
    v = str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v      # stop spreadsheet formula injection


@app.get("/admin/sales.csv")
@admin_required
def admin_sales_csv():
    day = _day_arg()
    with _write_lock, DB() as db:
        if day != "all":
            sync_sales(db, day)
        rows = _sales_rows(db, day)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Name", "Item", "Color", "Collect where", "Amount", "Total price", "Paid", "Note"])
    for r in rows:
        w.writerow([r["day"], _csv_cell(r["name"]), _csv_cell(r["item"]), _csv_cell(r["color"]), _csv_cell(r["pickup"]),
                    r["qty"], f"{r['cents'] / 100:.2f}", "yes" if r["paid"] else "no", _csv_cell(r["note"])])
    w.writerow([])
    w.writerow(["Total", "", "", "", "", sum(r["qty"] for r in rows), f"{sum(r['cents'] for r in rows) / 100:.2f}", "", ""])
    w.writerow(["Paid", "", "", "", "", "", f"{sum(r['cents'] for r in rows if r['paid']) / 100:.2f}", "", ""])
    resp = Response("\ufeff" + buf.getvalue(), mimetype="text/csv; charset=utf-8")
    resp.headers["Content-Disposition"] = f'attachment; filename="jolly-sales-{day}.csv"'
    return resp


# ---------- weekly sheet (template from the owner's spreadsheet: one row per week, Mon-Fri columns) ----------
GRID_START = datetime(2026, 11, 30).date()          # a Monday: the week that contains Dec 1, 2026
GRID_WEEKS = 30
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
GRID_SEED = {"2026-11-30": "N/A", "2026-12-01": "N/A", "2026-12-02": "N/A"}   # days before sales began


def _grid_overrides(db):
    try:
        v = json.loads(get_setting(db, "sales_grid", "") or "{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def _seed_sales(db):
    """The old imported 'Earlier sales' rows (from the first spreadsheet) were removed on request.
    One-time clean-up of any that are still in the database; nothing is imported any more."""
    if get_setting(db, "earlier_removed", ""):
        return
    db.q("DELETE FROM sales WHERE order_id=0 AND name='Earlier sales' AND note='imported'")
    put_setting(db, "earlier_removed", "1")
    if not get_setting(db, "sales_grid", ""):
        put_setting(db, "sales_grid", json.dumps(GRID_SEED))


def _grid(db):
    ov = _grid_overrides(db)
    sums = {d: c for d, c in db.q("SELECT day, SUM(cents) FROM sales GROUP BY day").fetchall()}
    weeks = []
    for w in range(GRID_WEEKS):
        start = GRID_START + timedelta(days=7 * w)
        cells = []
        for i in range(5):
            d = (start + timedelta(days=i)).isoformat()
            if d in ov:
                cells.append(dict(day=d, value=ov[d], kind="manual"))
            elif d in sums:
                cells.append(dict(day=d, value=round(sums[d] / 100, 2), kind="auto"))
            else:
                cells.append(dict(day=d, value="", kind=""))
        nums = [c["value"] for c in cells if isinstance(c["value"], (int, float))]
        weeks.append(dict(start=start.isoformat(), cells=cells, total=round(sum(nums), 2),
                          avg=round(sum(nums) / len(nums), 2) if nums else 0))
    return weeks


@app.get("/admin/sales/grid")
@admin_required
def admin_sales_grid():
    with _write_lock, DB() as db:
        _seed_sales(db)
        return jsonify(days=DAY_NAMES, weeks=_grid(db))


@app.post("/admin/sales/grid")
@admin_required
def admin_sales_grid_set():
    day, val = request.form.get("day", ""), request.form.get("value", "").strip()
    if not DAY_RE.match(day):
        abort(400)
    if val == "":
        stored = None
    elif val.lower() in ("n/a", "na"):
        stored = "N/A"
    else:
        c = _money_cents(val)
        if c is None:
            return jsonify(error="Enter an amount like 3.80, N/A, or leave it empty."), 400
        stored = round(c / 100, 2)
    with _write_lock, DB() as db:
        ov = _grid_overrides(db)
        if stored is None:
            ov.pop(day, None)
        else:
            ov[day] = stored
        put_setting(db, "sales_grid", json.dumps(ov))
    return jsonify(ok=True)


@app.get("/admin/sales.xlsx")
@admin_required
def admin_sales_xlsx():
    import openpyxl
    from openpyxl.styles import Font
    with _write_lock, DB() as db:
        _seed_sales(db)
        weeks, rows = _grid(db), _sales_rows(db, "all")
    wb = openpyxl.Workbook()
    ws0 = wb.active
    ws0.title = "Pricing"
    ws = wb.create_sheet("Sales")
    ws.append(["Week"] + ["Day"] * 5 + ["Total money", "Avg. Per Day"])
    ws.append(["---------------------"] + DAY_NAMES)
    for r, w in enumerate(weeks, start=3):
        ws.cell(r, 1, datetime.fromisoformat(w["start"])).number_format = "yyyy-mm-dd"
        for i, c in enumerate(w["cells"]):
            if c["value"] != "":
                cell = ws.cell(r, 2 + i, c["value"])
                if c["value"] != "N/A":
                    cell.number_format = '"$"#,##0.00'
        ws.cell(r, 7, f"=SUM(B{r}:F{r})").number_format = '"$"#,##0.00'
        ws.cell(r, 8, f"=IFERROR(AVERAGE(B{r}:F{r}), 0)").number_format = '"$"#,##0.00'
    ws.column_dimensions["A"].width = 12.4
    ws.column_dimensions["G"].width = 14.6
    ws.column_dimensions["H"].width = 12
    for c in ws[1]:
        c.font = Font(bold=True)
    led = wb.create_sheet("Orders log")
    led.append(["Date", "Name", "Item", "Color", "Collect where", "Amount", "Total price", "Paid", "Note"])
    for r in rows:
        led.append([r["day"], _csv_cell(r["name"]), _csv_cell(r["item"]), _csv_cell(r["color"]), _csv_cell(r["pickup"]),
                    r["qty"], r["cents"] / 100, "yes" if r["paid"] else "no", _csv_cell(r["note"])])
        led.cell(led.max_row, 7).number_format = '"$"#,##0.00'
    for c in led[1]:
        c.font = Font(bold=True)
    buf = io.BytesIO()
    wb.save(buf)
    resp = Response(buf.getvalue(), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp.headers["Content-Disposition"] = 'attachment; filename="Jolly_Ranchers_Spreadsheet.xlsx"'
    return resp


@app.post("/admin/backup/save")
@admin_required
def admin_backup_save():
    w = save_check()
    if w:
        flash(w.strip(), "err")
    else:
        flash("Saved to GitHub just now.", "ok")
    return redirect(url_for("admin"))


def _price_cents(text):
    """'2.25', '$2.25', '75c' or '75 cents' -> cents, or None if it doesn't parse."""
    t = text.strip().lower().replace("$", "").replace(" ", "")
    try:
        if t.endswith("cents"):
            v = int(t[:-5])
        elif t.endswith("c") and "." not in t:
            v = int(t[:-1])
        else:
            v = int(round(float(t) * 100))
    except ValueError:
        return None
    return v if 1 <= v <= 5000 else None


@app.errorhandler(Exception)
def _unhandled(e):
    """Log the real error; on staff pages also say what it was, so it can be reported and fixed."""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    app.logger.exception("Unhandled error on %s", request.path)
    if request.path.startswith("/admin"):
        return Response("Something went wrong on the server.\n\n%s: %s\n\nSend this message to whoever runs the site." % (type(e).__name__, str(e)[:300]),
                        status=500, mimetype="text/plain")
    return Response("Internal Server Error", status=500, mimetype="text/plain")


@app.get("/terms")
def terms():
    return render_template("legal.html", kind="terms", title="Terms of Service")


@app.get("/privacy")
def privacy():
    return render_template("legal.html", kind="privacy", title="Privacy Policy")


@app.get("/photo")
def item_photo():
    """Public: the staff-uploaded picture for a menu item."""
    with DB() as db:
        data = get_photos(db).get(request.args.get("n", ""))
    if not data:
        abort(404)
    resp = Response(base64.b64decode(data), mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.post("/admin/photo")
@admin_required
def admin_photo():
    name, data = request.form.get("name", ""), request.form.get("data", "")
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError:
        raw = b""
    if len(raw) > 150_000 or raw[:3] != b"\xff\xd8\xff":
        return jsonify(error="That picture didn't work. Try a different photo."), 400
    with _write_lock, DB() as db:
        if name not in dict(get_menu(db)):
            return jsonify(error="Unknown menu item."), 400
        photos = get_photos(db)
        photos[name] = data
        put_setting(db, "photos", json.dumps(photos))
    return jsonify(ok=True)


@app.post("/admin/photo/delete")
@admin_required
def admin_photo_delete():
    with _write_lock, DB() as db:
        photos = get_photos(db)
        photos.pop(request.form.get("name", ""), None)
        put_setting(db, "photos", json.dumps(photos))
    return jsonify(ok=True)


@app.post("/admin/menu/add")
@admin_required
def admin_menu_add():
    """Add an item, or change the price of an existing one (same name, ignoring capitals)."""
    name, cents = norm(request.form.get("name", "")), _price_cents(request.form.get("price", ""))
    if not (1 < len(name) <= 40) or "|" in name:
        flash("Item name must be 2-40 characters.", "err")
    elif name.casefold() == DEFAULT_CANDY.casefold():
        flash("Jolly Rancher is built in. Its price depends on the color (10 cents any, 25 cents chosen).", "err")
    elif cents is None:
        flash("Enter a price like 1.50 (dollars) or 75c, between 1 cent and $50.", "err")
    else:
        with _write_lock, DB() as db:
            items, hit = get_menu(db), None
            for i, (n, _) in enumerate(items):
                if n.casefold() == name.casefold():
                    hit = i
            if hit is not None:
                items[hit] = (items[hit][0], cents)
            elif len(items) >= 60:
                flash("The menu is full (60 items). Remove one first.", "err")
                return redirect(url_for("admin"))
            else:
                items.append((name, cents))
            save_menu(db, items)
        flash(f"{'Updated' if hit is not None else 'Added'} {name}: "
              f"{'$%.2f' % (cents / 100) if cents >= 100 else str(cents) + ' cents'}.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/menu/remove")
@admin_required
def admin_menu_remove():
    name = request.form.get("name", "")
    with _write_lock, DB() as db:
        items = get_menu(db)
        if name == DEFAULT_CANDY or name not in [n for n, _ in items]:
            flash("That item can't be removed.", "err")
            return redirect(url_for("admin"))
        save_menu(db, [(n, c) for n, c in items if n != name])
        put_setting(db, "out_of_candy", "|".join(n for n in get_setting(db, "out_of_candy").split("|") if n and n != name))
    flash(f"Removed {name} from the menu. Old orders for it stay in the list.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/block")
@admin_required
def admin_block():
    """Block a name, phone number or email (the Block button on an account sends the person's number AND name)."""
    entries = []
    for w in request.form.getlist("who"):
        if norm(w):
            e, err = block_entry(w)
            if err:
                flash(err, "err")
                return redirect(url_for("admin"))
            entries.append(e)
    if not entries:
        flash("Enter a name, phone number or email to block.", "err")
        return redirect(url_for("admin"))
    with _write_lock, DB() as db:
        lst = blocklist(db)
        for entry in entries:
            lst = [b for b in lst if not (b["t"] == entry["t"] and b["v"] == entry["v"])] + [entry]
        put_setting(db, "blocklist", json.dumps(lst))
    flash("Blocked " + ", ".join(e["label"] for e in entries) + ": they can't sign up, sign in or order.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/unblock")
@admin_required
def admin_unblock():
    try:
        i = int(request.form.get("i", ""))
    except ValueError:
        abort(400)
    with _write_lock, DB() as db:
        lst = blocklist(db)
        if 0 <= i < len(lst):
            gone = lst.pop(i)
            put_setting(db, "blocklist", json.dumps(lst))
            flash(f"Unblocked {gone['label']}.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/schedule")
@admin_required
def admin_schedule():
    if request.form.get("remove") == "1":
        with _write_lock, DB() as db:
            db.q("DELETE FROM settings WHERE key='schedule_pdf'")
        flash("Schedule PDF removed.", "ok")
        return redirect(url_for("admin"))
    f = request.files.get("pdf")
    data = f.read(MAX_PDF + 1) if f else b""
    if not data.startswith(b"%PDF-"):
        flash("Choose a PDF file.", "err")
    elif len(data) > MAX_PDF:
        flash(f"That PDF is too big (max {MAX_PDF // 1000} KB).", "err")
    else:
        with _write_lock, DB() as db:
            put_setting(db, "schedule_pdf", base64.b64encode(data).decode())
        w = save_check()
        flash("Schedule PDF saved. Signed-in students can now open it from the order form."
              + (w or " Backed up to GitHub."), "err" if w else "ok")
    return redirect(url_for("admin"))


# ---------- staff push alerts ----------
@app.get("/admin/push/status")
@admin_required
def admin_push_status():
    with DB() as db:
        n = db.q("SELECT COUNT(*) FROM push_subs WHERE phone=?", ("staff:" + g.staff,)).fetchone()[0]
    return jsonify(push=PUSH_OK, devices=n, key=vapid_keys()[1] if PUSH_OK else "", staff=g.staff)


@app.post("/admin/push/subscribe")
@admin_required
def admin_push_subscribe():
    if not PUSH_OK:
        abort(403)
    sub = request.get_json(silent=True) or {}
    ok = (isinstance(sub.get("endpoint"), str) and sub["endpoint"].startswith("https://") and len(sub["endpoint"]) < 800
          and isinstance(sub.get("keys"), dict) and sub["keys"].get("p256dh") and sub["keys"].get("auth"))
    if not ok:
        return jsonify(error="Bad subscription."), 400
    clean = {"endpoint": sub["endpoint"], "keys": {"p256dh": str(sub["keys"]["p256dh"])[:200], "auth": str(sub["keys"]["auth"])[:100]}}
    key = "staff:" + g.staff
    with _write_lock, DB() as db:
        db.q("""INSERT INTO push_subs (endpoint, phone, sub, created_at) VALUES (?,?,?,?)
                ON CONFLICT (endpoint) DO UPDATE SET phone=excluded.phone, sub=excluded.sub""",
             (clean["endpoint"], key, json.dumps(clean), datetime.now(TZ).isoformat(timespec="seconds")))
        db.q("DELETE FROM push_subs WHERE phone=? AND endpoint NOT IN "
             "(SELECT endpoint FROM push_subs WHERE phone=? ORDER BY created_at DESC LIMIT 6)", (key, key))
    log_event(g.staff, "Turned on notifications on a device")
    return jsonify(ok=True)


@app.post("/admin/push/unsubscribe")
@admin_required
def admin_push_unsubscribe():
    endpoint = (request.get_json(silent=True) or {}).get("endpoint", "")
    with _write_lock, DB() as db:
        db.q("DELETE FROM push_subs WHERE phone=? AND endpoint=?", ("staff:" + g.staff, endpoint))
    return jsonify(ok=True)


# ---------- staff chat: group chat + private messages between staff ----------
def _team_read(db, me):
    try:
        v = json.loads(get_setting(db, "team_read:" + me, "") or "{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def _team_thread(db, me, other):
    if other == "all":
        rows = db.q("SELECT id, sender, body, created_at FROM staff_msgs WHERE recipient='all' ORDER BY id DESC LIMIT 100").fetchall()
    else:
        rows = db.q("""SELECT id, sender, body, created_at FROM staff_msgs WHERE recipient<>'all' AND
                       ((sender=? AND recipient=?) OR (sender=? AND recipient=?)) ORDER BY id DESC LIMIT 100""",
                    (me, other, other, me)).fetchall()
    return [dict(id=r[0], sender=r[1], body=r[2], at=r[3]) for r in rows][::-1]


def _mark_team_read(db, me, other, msgs):
    if msgs:
        rd = _team_read(db, me)
        rd[other] = max(rd.get(other, 0), msgs[-1]["id"])
        put_setting(db, "team_read:" + me, json.dumps(rd))


@app.get("/admin/team")
@admin_required
def admin_team():
    me = g.staff
    with DB() as db:
        rd = _team_read(db, me)
        out = []
        for other in ["all"] + [n for n in STAFF if n != me]:
            if other == "all":
                q, args = "recipient='all' AND sender<>?", (me,)
                last = db.q("SELECT body, sender FROM staff_msgs WHERE recipient='all' ORDER BY id DESC LIMIT 1").fetchone()
            else:
                q, args = "sender=? AND recipient=?", (other, me)
                last = db.q("""SELECT body, sender FROM staff_msgs WHERE recipient<>'all' AND
                               ((sender=? AND recipient=?) OR (sender=? AND recipient=?)) ORDER BY id DESC LIMIT 1""",
                            (me, other, other, me)).fetchone()
            unread = db.q(f"SELECT COUNT(*) FROM staff_msgs WHERE {q} AND id>?", args + (rd.get(other, 0),)).fetchone()[0]
            out.append(dict(who=other, name="Staff group chat" if other == "all" else other, unread=unread,
                            last=((last[1] + ": " if last and other == "all" else "") + last[0])[:60] if last else ""))
    return jsonify(threads=out, unread=sum(t["unread"] for t in out), me=me)


@app.get("/admin/team/thread")
@admin_required
def admin_team_thread():
    other = request.args.get("with", "all")
    if other != "all" and (other not in STAFF or other == g.staff):
        abort(404)
    with _write_lock, DB() as db:
        msgs = _team_thread(db, g.staff, other)
        _mark_team_read(db, g.staff, other, msgs)
    return jsonify(messages=msgs, me=g.staff)


@app.post("/admin/team/send")
@admin_required
def admin_team_send():
    other, body = request.form.get("with", "all"), norm(request.form.get("body", ""))
    if other != "all" and (other not in STAFF or other == g.staff):
        abort(404)
    if not body or len(body) > MAX_MSG:
        return jsonify(error=f"Message must be 1-{MAX_MSG} characters."), 400
    now = datetime.now(TZ)
    with _write_lock, DB() as db:
        db.q("INSERT INTO staff_msgs (sender, recipient, body, created_at) VALUES (?,?,?,?)",
             (g.staff, other, body, now.isoformat(timespec="seconds")))
        db.q("DELETE FROM staff_msgs WHERE id NOT IN (SELECT id FROM staff_msgs ORDER BY id DESC LIMIT 3000)")
        msgs = _team_thread(db, g.staff, other)
        _mark_team_read(db, g.staff, other, msgs)
    if other == "all":
        notify_staff("Staff group chat · " + g.staff, body, tag="team-all", exclude=g.staff)
    else:
        notify_staff("Message from " + g.staff, body, tag="team-" + g.staff, only=[other])
    return jsonify(messages=msgs, me=g.staff)


# ---------- activity log ----------
@app.get("/admin/logs")
@admin_required
def admin_logs():
    who = request.args.get("staff", "")
    with DB() as db:
        if who in STAFF or who in ("(customer)", "?"):
            rows = db.q("SELECT id, at, staff, action, detail FROM logs WHERE staff=? ORDER BY id DESC LIMIT 300", (who,)).fetchall()
        else:
            rows = db.q("SELECT id, at, staff, action, detail FROM logs ORDER BY id DESC LIMIT 300").fetchall()
    return jsonify(logs=[dict(id=r[0], at=r[1], staff=r[2], action=r[3], detail=r[4]) for r in rows])


# ---------- sales stats for the charts ----------
@app.get("/admin/stats")
@admin_required
def admin_stats():
    try:
        n = max(7, min(120, int(request.args.get("days", "30"))))
    except ValueError:
        n = 30
    end = datetime.now(TZ).date()
    start = end - timedelta(days=n - 1)
    with DB() as db:
        sales = db.q("SELECT day, item, color, cents, paid, name, qty FROM sales").fetchall()
        stamps = db.q("SELECT created_at, day FROM orders").fetchall()
    daily = {(start + timedelta(days=i)).isoformat(): [0, 0] for i in range(n)}
    items, colors, people = {}, {}, {}
    total = paid = pieces = 0
    all_days = {}
    for day, item, color, cents, is_paid, name, qty in sales:
        total += cents
        paid += cents if is_paid else 0
        pieces += qty
        all_days[day] = all_days.get(day, 0) + cents
        if day in daily:
            daily[day][0] += cents
            daily[day][1] += qty
        if start.isoformat() <= day <= end.isoformat():
            it = items.setdefault(item or "(blank)", [0, 0]); it[0] += qty; it[1] += cents
            if item == DEFAULT_CANDY:
                co = colors.setdefault(color or "Any", [0, 0]); co[0] += qty; co[1] += cents
            pe = people.setdefault(name or "(blank)", [0, 0]); pe[0] += qty; pe[1] += cents
    hours = [0] * 24
    for created, day in stamps:
        if start.isoformat() <= (day or "") <= end.isoformat():
            try:
                hours[int(created[11:13])] += 1
            except (ValueError, IndexError):
                pass
    wd = [0] * 7
    for day, cents in all_days.items():
        try:
            wd[datetime.fromisoformat(day).weekday()] += cents
        except ValueError:
            pass
    best = max(all_days.items(), key=lambda kv: kv[1], default=("", 0))
    srt = lambda d: [dict(label=k, pieces=v[0], cents=v[1]) for k, v in sorted(d.items(), key=lambda kv: -kv[1][1])]
    return jsonify(
        days=n,
        kpi=dict(total=total, paid=paid, unpaid=total - paid, pieces=pieces, active_days=len([d for d in all_days.values() if d]),
                 avg_day=round(total / len(all_days)) if all_days else 0, best_day=best[0], best_cents=best[1],
                 range_total=sum(v[0] for v in daily.values())),
        daily=[dict(day=d, cents=v[0], pieces=v[1]) for d, v in daily.items()],
        items=srt(items)[:12], colors=srt(colors), people=srt(people)[:8], hours=hours, weekdays=wd)


# ---------- profits tracker + shopping list ----------
STORE = "Dollarama - Park Royal (2002 Park Royal S, West Vancouver)"
# Starting costs. Prices are Dollarama shelf prices reported by Narcity's Dollarama price articles (not specific to the Park Royal
# store, and they can be out of date), so check them when you shop and edit them in the Profits tab. "per_pack" is how many of OUR
# sold units one pack gives; those numbers are estimates. Items with no known price are left out until someone enters one.
DEFAULT_COSTS = {
    "Jolly Rancher": dict(pack_cents=150, per_pack=36, note="198 g bag, $1.50 at Dollarama. About 36 candies per bag (estimate)."),
    "Rockets": dict(pack_cents=150, per_pack=5, note="135 g bag, $1.50 at Dollarama. 5 rolls per bag is an estimate."),
    "Skor bar": dict(pack_cents=99, per_pack=1, note="39 g pack, $0.99 at Dollarama."),
    "Chocolate toonies": dict(pack_cents=125, per_pack=1, note="42 g pack, $1.25 at Dollarama."),
    "Sour Patch Kids (handful)": dict(pack_cents=250, per_pack=10, note="150 g bag, $2.50 at Dollarama. About 10 handfuls is an estimate."),
    "Maynards Fuzzy Peach (handful)": dict(pack_cents=250, per_pack=10, note="154 g bag, $2.50 at Dollarama. About 10 handfuls is an estimate."),
}


def _json_setting(db, key, default):
    try:
        v = json.loads(get_setting(db, key, "") or "null")
    except ValueError:
        v = None
    return default if v is None else v


def get_costs(db):
    v = _json_setting(db, "costs", None)
    return v if isinstance(v, dict) else {k: dict(x, store=STORE) for k, x in DEFAULT_COSTS.items()}


def unit_cost(costs, item):
    """Cost in cents of ONE sold unit of this item, or None if we don't know it."""
    c = costs.get(item)
    if not c or not c.get("pack_cents") or not c.get("per_pack"):
        return None
    return c["pack_cents"] / c["per_pack"]


# ---------- coupons ----------
def get_coupons(db):
    out = []
    for c in _json_setting(db, "coupons", []):
        if isinstance(c, dict) and c.get("code"):
            out.append(dict(code=str(c["code"]), kind="cents" if c.get("kind") == "cents" else "pct", value=int(c.get("value", 0)),
                            max_uses=int(c.get("max_uses", 0)), used=int(c.get("used", 0)), expires=str(c.get("expires", "")),
                            active=bool(c.get("active", True)),
                            used_by=[str(x) for x in c.get("used_by", []) if x][-5000:]))
    return out


def save_coupons(db, items):
    put_setting(db, "coupons", json.dumps(items))


def coupon_problem(c, today_s, phone=""):
    """Why a coupon can't be used right now, or '' if it is fine. Each account can use a coupon only once."""
    if phone and phone in c.get("used_by", []):
        return "You've already used that coupon. Each coupon works once per account."
    if not c["active"]:
        return "That code isn't active."
    if c["expires"] and today_s > c["expires"]:
        return "That code has expired."
    if c["max_uses"] and c["used"] >= c["max_uses"]:
        return "That code has been used up."
    return ""


def coupon_discount(c, total_cents):
    d = total_cents * c["value"] / 100 if c["kind"] == "pct" else c["value"]
    return min(round5(d), total_cents)          # whole nickels only, never more than the order


def coupon_label(c):
    return f"{c['value']}% off" if c["kind"] == "pct" else f"${c['value'] / 100:.2f} off"


@app.post("/coupon/check")
def coupon_check():
    check_csrf()
    if rate_limited("coupon", 30, 300):
        return jsonify(error="Too many tries. Wait a few minutes."), 429
    code = re.sub(r"[^A-Z0-9\-]", "", request.form.get("code", "").upper())
    with DB() as db:
        c = next((x for x in get_coupons(db) if x["code"] == code), None)
    if not c:
        return jsonify(error="That code isn't valid."), 404
    acct_ = current_account()
    prob = coupon_problem(c, today(), acct_["phone"] if acct_ else "")
    if prob:
        return jsonify(error=prob), 400
    return jsonify(ok=True, code=c["code"], kind=c["kind"], value=c["value"], label=coupon_label(c))


@app.get("/admin/coupons")
@admin_required
def admin_coupons():
    with DB() as db:
        return jsonify(coupons=[{k: v for k, v in c.items() if k != "used_by"} for c in get_coupons(db)], today=today())


@app.post("/admin/coupon/add")
@admin_required
def admin_coupon_add():
    code = re.sub(r"[^A-Z0-9\-]", "", request.form.get("code", "").upper())
    kind = "cents" if request.form.get("kind") == "cents" else "pct"
    raw = request.form.get("value", "").strip().lstrip("$")
    try:
        value = int(round(float(raw) * (100 if kind == "cents" else 1)))
    except ValueError:
        return jsonify(error="Enter the discount amount."), 400
    if not 3 <= len(code) <= 20:
        return jsonify(error="The code needs 3 to 20 letters or numbers."), 400
    if kind == "pct" and not 1 <= value <= 100:
        return jsonify(error="Percent off must be between 1 and 100."), 400
    if kind == "cents":
        value = round5(value)                  # coupons come off in 5-cent steps so the total stays payable in coins
        if not 5 <= value <= 5000:
            return jsonify(error="Dollars off must be between $0.05 and $50."), 400
    mu = request.form.get("max_uses", "").strip()
    if mu and (not mu.isdigit() or int(mu) > 100000):
        return jsonify(error="Max uses must be a whole number (or empty for unlimited)."), 400
    exp = request.form.get("expires", "").strip()
    if exp:
        try:
            datetime.strptime(exp, "%Y-%m-%d")
        except ValueError:
            return jsonify(error="That expiry date doesn't look right."), 400
    with _write_lock, DB() as db:
        items = get_coupons(db)
        if any(c["code"] == code for c in items):
            return jsonify(error="That code already exists."), 400
        if len(items) >= 100:
            return jsonify(error="Too many coupons. Delete some first."), 400
        items.append(dict(code=code, kind=kind, value=value, max_uses=int(mu or 0), used=0, expires=exp, active=True, used_by=[]))
        save_coupons(db, items)
    return jsonify(ok=True)


@app.post("/admin/coupon/toggle")
@admin_required
def admin_coupon_toggle():
    with _write_lock, DB() as db:
        items = get_coupons(db)
        for c in items:
            if c["code"] == request.form.get("code"):
                c["active"] = not c["active"]
        save_coupons(db, items)
    return jsonify(ok=True)


@app.post("/admin/coupon/delete")
@admin_required
def admin_coupon_delete():
    with _write_lock, DB() as db:
        save_coupons(db, [c for c in get_coupons(db) if c["code"] != request.form.get("code")])
    return jsonify(ok=True)


# ---------- leaderboard (home page) ----------
_lb_cache = {"t": 0, "rows": []}


def leaderboard():
    if time.time() - _lb_cache["t"] < 20:
        return _lb_cache["rows"]
    with DB() as db:
        rows = db.q("SELECT name, SUM(cents), SUM(qty) FROM sales WHERE name<>'' GROUP BY name ORDER BY SUM(cents) DESC, SUM(qty) DESC LIMIT 3").fetchall()
    out = []
    for name, cents, qty in rows:
        parts = name.split()
        short = parts[0] + (" " + parts[-1][0] + "." if len(parts) > 1 else "")
        out.append(dict(name=short, cents=int(cents or 0), pieces=int(qty or 0)))
    _lb_cache.update(t=time.time(), rows=out)
    return out


# ---------- my candy stats (signed-in customers see only their own orders) ----------
def my_stats(phone):
    with DB() as db:
        rows = db.q("SELECT s.item, s.color, s.cents, s.qty, s.day, o.created_at FROM sales s JOIN orders o ON o.id = s.order_id WHERE o.phone=? ORDER BY s.day, o.created_at",
                    (phone,)).fetchall()
    items, colors, stamps = {}, {}, set()
    spent = pieces = 0
    first = last = ""
    for item, color, cents, qty, day, stamp in rows:
        cents, qty = int(cents or 0), int(qty or 1)
        spent += cents
        pieces += qty
        stamps.add(stamp)
        first = first or day
        last = day
        it = items.setdefault(item, {"item": item, "pieces": 0, "cents": 0})
        it["pieces"] += qty
        it["cents"] += cents
        if item == DEFAULT_CANDY and color:
            colors[color] = colors.get(color, 0) + qty
    top = sorted(items.values(), key=lambda x: (-x["pieces"], -x["cents"], x["item"]))
    fav_color = max(colors.items(), key=lambda kv: (kv[1], kv[0]))[0] if colors else ""
    return {"spent": spent, "pieces": pieces, "orders": len(stamps), "top": top[:6], "kinds": len(items), "fav_color": fav_color, "first": first, "last": last}


# ---------- my orders + cancelling (customers only ever see and cancel their own) ----------
def my_orders(phone, days=14):
    since = (datetime.now(TZ).date() - timedelta(days=days)).isoformat()
    with DB() as db:
        rows = db.q("SELECT o.id, o.candy, o.color, o.qty, o.status, o.day, o.created_at, o.pickup, COALESCE(SUM(s.cents), 0) "
                    "FROM orders o LEFT JOIN sales s ON s.order_id = o.id WHERE o.phone=? AND o.day>=? "
                    "GROUP BY o.id, o.candy, o.color, o.qty, o.status, o.day, o.created_at, o.pickup ORDER BY o.id DESC",
                    (phone, since)).fetchall()
    groups = {}
    for oid, candy, color, qty, status, day, stamp, pickup, cents in rows:
        g_ = groups.setdefault((stamp, pickup), {"ids": [], "day": day, "stamp": stamp, "pickup": pickup, "status": status, "lines": [], "total": 0})
        g_["ids"].append(oid)
        g_["total"] += int(cents or 0)
        if status != "new":
            g_["status"] = status
        g_["lines"].append({"item": candy, "color": "" if color in ("", "Any") else color, "qty": int(qty or 1), "cents": int(cents or 0)})
    out = list(groups.values())
    for g_ in out:
        g_["can_cancel"] = g_["status"] == "new"
    return out[:20]


@app.post("/order/cancel")
def order_cancel():
    check_csrf()
    acct = current_account()
    if not acct:
        return jsonify(error="Please sign in first."), 403
    phone = acct["phone"]
    if rate_limited("cancel", 10, 3600, key=phone):
        return jsonify(error="That's a lot of cancellations. Please message the team instead."), 429
    ids = [int(x) for x in request.form.get("ids", "").split(",")[:MAX_IDS * 2] if x.strip().isdigit()]
    if not ids:
        return jsonify(error="We couldn't tell which order to cancel."), 400
    with _write_lock, DB() as db:
        marks = ",".join("?" * len(ids))
        mine = db.q(f"SELECT DISTINCT created_at FROM orders WHERE phone=? AND id IN ({marks})", (phone, *ids)).fetchall()
        if not mine:
            return jsonify(error="We couldn't find that order on your account."), 404
        rows = []
        for (stamp,) in mine:                                   # always cancel the whole order, never part of it
            rows += db.q("SELECT id, candy, qty, status, name FROM orders WHERE phone=? AND created_at=?", (phone, stamp)).fetchall()
        if any(r[3] != "new" for r in rows):
            return jsonify(error="That order is already ready or picked up, so it can't be cancelled here. Message the team if something is wrong."), 409
        oids = [r[0] for r in rows]
        marks = ",".join("?" * len(oids))
        notes = {n for (n,) in db.q(f"SELECT note FROM sales WHERE order_id IN ({marks})", oids).fetchall() if n and n.startswith("coupon ")}
        if notes:                                               # give the coupon back so it can be used again
            items = get_coupons(db)
            for x in items:
                if f"coupon {x['code']}" in notes and phone in x.get("used_by", []):
                    x["used_by"].remove(phone)
                    x["used"] = max(0, x["used"] - 1)
            save_coupons(db, items)
        counts = get_stock_counts(db)                           # put counted items back on the shelf
        back = {}
        for _, candy, qty, _, _ in rows:
            if candy in counts:
                back[candy] = back.get(candy, 0) + qty
        if back:
            for candy, n in back.items():
                counts[candy] += n
            put_setting(db, "stock_counts", json.dumps(counts))
        db.q(f"DELETE FROM sales WHERE order_id IN ({marks})", oids)
        db.q(f"DELETE FROM orders WHERE id IN ({marks})", oids)
    summary = ", ".join(f"{r[2]} × {r[1]}" for r in rows)
    log_event("(customer)", "Order cancelled", f"{rows[0][4]}: {summary}")
    notify_staff("Order cancelled", f"{rows[0][4]} cancelled: {summary}", tag="order")
    _lb_cache["t"] = 0
    return jsonify(ok=True)


# ---------- suggestion box + popular items ----------
_pop_cache = {"t": 0, "rows": []}


def popular_items():
    """Best-selling menu items in the last 30 days (for 'You might also like' in the cart)."""
    if time.time() - _pop_cache["t"] < 60:
        return _pop_cache["rows"]
    since = (datetime.now(TZ).date() - timedelta(days=30)).isoformat()
    with DB() as db:
        names = {n for n, _ in get_menu(db)}
        rows = db.q("SELECT item, SUM(qty) FROM sales WHERE day>=? AND item<>'' GROUP BY item ORDER BY SUM(qty) DESC LIMIT 12", (since,)).fetchall()
    out = [r[0] for r in rows if r[0] in names][:6]
    _pop_cache.update(t=time.time(), rows=out)
    return out


def get_suggestions(db):
    v = _json_setting(db, "suggestions", [])
    return [s for s in v if isinstance(s, dict) and s.get("id")] if isinstance(v, list) else []


@app.post("/suggest")
def suggest():
    check_csrf()
    acct = current_account()
    if not acct:
        return jsonify(error="Sign in first so we know who the suggestion is from."), 403
    text = norm(request.form.get("text", ""))
    kind = request.form.get("kind", "candy")
    kind = kind if kind in ("candy", "site", "other") else "other"
    if len(text) < 3:
        return jsonify(error="Write your suggestion first."), 400
    if len(text) > 300:
        return jsonify(error="Too long (max 300 characters)."), 400
    if rate_limited("suggest", 5, 86400, key=acct["phone"]):
        return jsonify(error="That's 5 suggestions today. Try again tomorrow."), 429
    with _write_lock, DB() as db:
        if is_blocked(db, acct["phone"], acct["name"]):
            return jsonify(error=BLOCKED_MSG), 403
        items = get_suggestions(db)
        nid = max([s["id"] for s in items], default=0) + 1
        items.append(dict(id=nid, name=acct["name"], text=text, kind=kind, at=datetime.now(TZ).isoformat(timespec="seconds"), done=False))
        put_setting(db, "suggestions", json.dumps(items[-300:]))
    notify_staff("New suggestion", f"{acct['name']}: {text}", tag="suggestion")
    return jsonify(ok=True)


@app.get("/admin/suggestions")
@admin_required
def admin_suggestions():
    with DB() as db:
        items = get_suggestions(db)
    items.sort(key=lambda s: (s.get("done", False), s.get("at", "")), reverse=False)
    open_ = [s for s in items if not s.get("done")]
    return jsonify(suggestions=sorted(open_, key=lambda s: s["at"], reverse=True) + sorted([s for s in items if s.get("done")], key=lambda s: s["at"], reverse=True), open=len(open_))


@app.post("/admin/suggestion/done")
@admin_required
def admin_suggestion_done():
    try:
        sid = int(request.form.get("id", ""))
    except ValueError:
        abort(400)
    with _write_lock, DB() as db:
        items = get_suggestions(db)
        for s in items:
            if s["id"] == sid:
                s["done"] = request.form.get("done") == "1"
        put_setting(db, "suggestions", json.dumps(items))
    return jsonify(ok=True)


@app.post("/admin/suggestion/delete")
@admin_required
def admin_suggestion_delete():
    try:
        sid = int(request.form.get("id", ""))
    except ValueError:
        abort(400)
    with _write_lock, DB() as db:
        put_setting(db, "suggestions", json.dumps([s for s in get_suggestions(db) if s["id"] != sid]))
    return jsonify(ok=True)


# ---------- payouts: who gets what share of the profit ----------
DEFAULT_PAYOUTS = {"basis": "profit", "people": [{"name": "Jacky", "pct": 50, "paid": 0}, {"name": "Darian", "pct": 40, "paid": 0}, {"name": "Mani", "pct": 10, "paid": 0}]}


def get_payouts(db):
    d = _json_setting(db, "payouts", None)
    if not isinstance(d, dict) or not isinstance(d.get("people"), list):
        return json.loads(json.dumps(DEFAULT_PAYOUTS))
    people = [dict(name=str(p.get("name", ""))[:30], pct=float(p.get("pct", 0)), paid=int(p.get("paid", 0))) for p in d["people"] if isinstance(p, dict)]
    return {"basis": "cash" if d.get("basis") == "cash" else "profit", "people": people}


@app.get("/admin/payouts")
@admin_required
def admin_payouts():
    with DB() as db:
        cfg = get_payouts(db)
        costs = get_costs(db)
        expenses = _json_setting(db, "expenses", [])
        rows = db.q("SELECT item, cents, qty FROM sales").fetchall()
    rev = cogs = 0.0
    for item, cents, qty in rows:
        u = unit_cost(costs, item)
        rev += cents
        cogs += (u * qty) if u is not None else 0.0
    spent = sum(e.get("cents", 0) for e in expenses)
    profit = round(rev - cogs) if cfg["basis"] == "profit" else round(rev - spent)
    pool = max(0, profit) // 5 * 5               # only whole nickels get split
    total_pct = sum(p["pct"] for p in cfg["people"])
    # share out the nickels: everyone gets the whole nickels of their share, leftovers go to the biggest remainders
    units = pool // 5
    exact = [units * p["pct"] / 100 for p in cfg["people"]]
    got = [int(math.floor(x + 1e-9)) for x in exact]
    target = int(math.floor(units * total_pct / 100 + 1e-9))
    for i in sorted(range(len(got)), key=lambda i: exact[i] - got[i], reverse=True):
        if sum(got) >= target:
            break
        got[i] += 1
    for p, g in zip(cfg["people"], got):
        p["share"] = g * 5
        p["paid"] = round5(p["paid"])
        p["owed"] = p["share"] - p["paid"]
    return jsonify(basis=cfg["basis"], people=cfg["people"], revenue=int(rev), cost=round(cogs), spent=spent, profit=profit, pool=pool,
                   total_pct=round(total_pct, 2), unassigned=pool - sum(got) * 5)


@app.post("/admin/payouts/save")
@admin_required
def admin_payouts_save():
    data = request.get_json(silent=True) or {}
    people = []
    for p in (data.get("people") or [])[:12]:
        name = norm(str(p.get("name", "")))[:30]
        try:
            pct = round(float(p.get("pct", 0)), 2)
            paid = round5(float(p.get("paid", 0)))
        except (TypeError, ValueError):
            return jsonify(error="Percent and paid amounts must be numbers."), 400
        if not name:
            return jsonify(error="Every row needs a name."), 400
        if not 0 <= pct <= 100 or paid < 0:
            return jsonify(error="Percent must be 0 to 100 and paid can't be negative."), 400
        people.append(dict(name=name, pct=pct, paid=paid))
    if sum(p["pct"] for p in people) > 100.0001:
        return jsonify(error="The percentages add up to more than 100%."), 400
    with _write_lock, DB() as db:
        put_payouts = {"basis": "cash" if data.get("basis") == "cash" else "profit", "people": people}
        put_setting(db, "payouts", json.dumps(put_payouts))
    return jsonify(ok=True)


@app.get("/admin/profits")
@admin_required
def admin_profits():
    try:
        n = max(7, min(365, int(request.args.get("days", "30"))))
    except ValueError:
        n = 30
    end = datetime.now(TZ).date()
    start = end - timedelta(days=n - 1)
    with DB() as db:
        costs = get_costs(db)
        menu_items = [m for m, _ in get_menu(db)]
        expenses = _json_setting(db, "expenses", [])
        rows = db.q("SELECT day, item, cents, qty FROM sales WHERE day>=? AND day<=?", (start.isoformat(), end.isoformat())).fetchall()
    daily = {(start + timedelta(days=i)).isoformat(): [0, 0.0] for i in range(n)}      # revenue, estimated cost
    items, unknown = {}, set()
    rev = cogs = 0
    for day, item, cents, qty in rows:
        u = unit_cost(costs, item)
        cost = (u * qty) if u is not None else 0.0
        if u is None:
            unknown.add(item or "(blank)")
        it = items.setdefault(item or "(blank)", dict(pieces=0, revenue=0, cost=0.0, known=u is not None))
        it["pieces"] += qty; it["revenue"] += cents; it["cost"] += cost
        rev += cents; cogs += cost
        daily[day][0] += cents; daily[day][1] += cost
    spent = sum(e["cents"] for e in expenses if start.isoformat() <= e.get("day", "") <= end.isoformat())
    return jsonify(
        days=n, store=STORE,
        kpi=dict(revenue=rev, cost=round(cogs), profit=round(rev - cogs), margin=round((rev - cogs) / rev * 100) if rev else 0,
                 spent=spent, cash_profit=rev - spent),
        daily=[dict(day=d, revenue=v[0], profit=round(v[0] - v[1])) for d, v in daily.items()],
        items=sorted([dict(item=k, pieces=v["pieces"], revenue=v["revenue"], cost=round(v["cost"]), profit=round(v["revenue"] - v["cost"]),
                           known=v["known"]) for k, v in items.items()], key=lambda x: -x["profit"]),
        unknown=sorted(unknown),
        costs=[dict(item=m, pack_cents=(costs.get(m) or {}).get("pack_cents", 0), per_pack=(costs.get(m) or {}).get("per_pack", 0),
                    note=(costs.get(m) or {}).get("note", ""), unit=round(unit_cost(costs, m) or 0, 1)) for m in menu_items],
        expenses=sorted(expenses, key=lambda e: -e["id"])[:100])


@app.post("/admin/costs/save")
@admin_required
def admin_costs_save():
    item = request.form.get("item", "")
    with _write_lock, DB() as db:
        if item not in [m for m, _ in get_menu(db)]:
            abort(404)
        costs = get_costs(db)
        c = dict(costs.get(item) or {})
        field, val = request.form.get("field", ""), request.form.get("value", "").strip()
        if field == "pack":
            v = _money_cents(val)
            if v is None:
                return jsonify(error="Enter what one pack costs, like 1.50."), 400
            c["pack_cents"] = v
        elif field == "per_pack":
            if not val.isdigit() or not 1 <= int(val) <= 5000:
                return jsonify(error="Enter how many sold units one pack gives (a whole number)."), 400
            c["per_pack"] = int(val)
        elif field == "note":
            c["note"] = norm(val)[:200]
        else:
            abort(400)
        c.setdefault("per_pack", 1); c.setdefault("pack_cents", 0)
        costs[item] = c
        put_setting(db, "costs", json.dumps(costs))
    return jsonify(ok=True)


@app.post("/admin/expenses/add")
@admin_required
def admin_expenses_add():
    desc, cents = norm(request.form.get("desc", ""))[:80], _money_cents(request.form.get("amount", ""))
    day = request.form.get("day", "")
    day = day if DAY_RE.match(day) else today()
    if not desc or not cents:
        return jsonify(error="Enter what you bought and how much it cost."), 400
    with _write_lock, DB() as db:
        ex = _json_setting(db, "expenses", [])
        ex.append(dict(id=max([e["id"] for e in ex], default=0) + 1, day=day, desc=desc, cents=cents, by=g.staff))
        put_setting(db, "expenses", json.dumps(ex[-1000:]))
    return jsonify(ok=True)


@app.post("/admin/expenses/delete")
@admin_required
def admin_expenses_delete():
    try:
        eid = int(request.form.get("id", ""))
    except ValueError:
        abort(400)
    with _write_lock, DB() as db:
        ex = [e for e in _json_setting(db, "expenses", []) if e["id"] != eid]
        put_setting(db, "expenses", json.dumps(ex))
    return jsonify(ok=True)


def _shop_items(db):
    v = _json_setting(db, "shopping", [])
    return v if isinstance(v, list) else []


@app.get("/admin/shopping")
@admin_required
def admin_shopping():
    cutoff = (datetime.now(TZ).date() - timedelta(days=6)).isoformat()
    with DB() as db:
        items = _shop_items(db)
        costs = get_costs(db)
        sold = dict(db.q("SELECT item, SUM(qty) FROM sales WHERE day>=? GROUP BY item", (cutoff,)).fetchall())
        names = [m for m, _ in get_menu(db)]
        out_now = candies_out(db)
    queued = {i["name"].casefold() for i in items if not i.get("done")}
    sugg = []
    for m in names:
        c = costs.get(m) or {}
        n = sold.get(m, 0) or 0
        if c.get("per_pack") and (n > 0 or m in out_now) and m.casefold() not in queued:
            packs = max(1, -(-n // c["per_pack"])) if n else 1
            sugg.append(dict(name=m, qty=packs, est=c.get("pack_cents", 0) * packs, sold=n, out=m in out_now,
                             why=("out of stock" if m in out_now else "") + (", " if m in out_now and n else "") + (f"sold {n} in the last 7 days" if n else "")))
    sugg.sort(key=lambda x: (not x["out"], -x["sold"]))
    return jsonify(items=items, suggestions=sugg[:10], menu=names, store=STORE,
                   est_total=sum(i.get("est_cents", 0) * i.get("qty", 1) for i in items if not i.get("done")))


@app.post("/admin/shopping/add")
@admin_required
def admin_shopping_add():
    name = norm(request.form.get("name", ""))[:60]
    try:
        qty = max(1, min(999, int(request.form.get("qty", "1") or "1")))
    except ValueError:
        qty = 1
    est = _money_cents(request.form.get("est", "") or "0")
    if not name or est is None:
        return jsonify(error="Enter what to buy (and a price like 1.50 if you know it)."), 400
    store = norm(request.form.get("store", ""))[:80] or STORE
    with _write_lock, DB() as db:
        items = _shop_items(db)
        items.append(dict(id=max([i["id"] for i in items], default=0) + 1, name=name, qty=qty, store=store, est_cents=est,
                          done=False, by=g.staff, at=datetime.now(TZ).isoformat(timespec="seconds")))
        put_setting(db, "shopping", json.dumps(items[-300:]))
    return jsonify(ok=True)


@app.post("/admin/shopping/done")
@admin_required
def admin_shopping_done():
    """Mark an item bought (or un-bought). If you say what you paid, it is also saved as an expense for the profit tracker."""
    try:
        iid = int(request.form.get("id", ""))
    except ValueError:
        abort(400)
    done = request.form.get("done") == "1"
    paid_raw = request.form.get("paid", "").strip()
    paid = _money_cents(paid_raw) if paid_raw else None
    if paid_raw and paid is None:
        return jsonify(error="Enter what you paid, like 3.50."), 400
    with _write_lock, DB() as db:
        items = _shop_items(db)
        it = next((i for i in items if i["id"] == iid), None)
        if not it:
            abort(404)
        it["done"] = done
        it["bought_by"] = g.staff if done else ""
        put_setting(db, "shopping", json.dumps(items))
        if done and paid:
            ex = _json_setting(db, "expenses", [])
            ex.append(dict(id=max([e["id"] for e in ex], default=0) + 1, day=today(), desc=f"{it['qty']} × {it['name']} ({it['store'].split(' (')[0]})",
                           cents=paid, by=g.staff))
            put_setting(db, "expenses", json.dumps(ex[-1000:]))
    return jsonify(ok=True)


@app.post("/admin/shopping/delete")
@admin_required
def admin_shopping_delete():
    with _write_lock, DB() as db:
        items = _shop_items(db)
        if request.form.get("id") == "done":
            items = [i for i in items if not i.get("done")]
        else:
            try:
                iid = int(request.form.get("id", ""))
            except ValueError:
                abort(400)
            items = [i for i in items if i["id"] != iid]
        put_setting(db, "shopping", json.dumps(items))
    return jsonify(ok=True)


# ---------- scheduled restocks ----------
def _restocks(db):
    v = _json_setting(db, "restocks", [])
    return v if isinstance(v, list) else []


def _restock_due(r, now):
    """True when it's time to remind staff about this restock (its day, at its time or 8:00 am)."""
    try:
        at = datetime.strptime(r["day"] + " " + (r.get("time") or "08:00"), "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    except ValueError:
        return False
    return not r.get("done") and not r.get("reminded") and now >= at


def check_restock_reminders():
    """Push-remind staff about restocks that are due. Runs every minute in the background."""
    now = datetime.now(TZ)
    todo = []
    with _write_lock, DB() as db:
        rs = _restocks(db)
        changed = False
        for r in rs:
            if _restock_due(r, now):
                r["reminded"] = True
                changed = True
                todo.append(dict(r))
        if changed:
            put_setting(db, "restocks", json.dumps(rs))
    for r in todo:
        who = r.get("who") or ""
        text = f"Restock trip today at {r.get('store', '').split(' (')[0] or 'the store'}" + (f" ({r['time']})" if r.get("time") else "")
        if r.get("items"):
            text += ": " + ", ".join(r["items"][:6])
        notify_staff("Restock reminder" + (f" for {who}" if who else ""), text, url="/admin", tag="restock-" + str(r.get("id")),
                     only=[who] if who in STAFF else None)
    if todo and GH_ON:
        _dirty.set()


def _restock_worker():
    while True:
        time.sleep(60)
        try:
            check_restock_reminders()
        except Exception:
            pass


threading.Thread(target=_restock_worker, daemon=True).start()


@app.get("/admin/restocks")
@admin_required
def admin_restocks():
    now = datetime.now(TZ)
    with DB() as db:
        rs = _restocks(db)
    for r in rs:
        r["overdue"] = (not r.get("done")) and r["day"] < now.date().isoformat()
    rs.sort(key=lambda r: (r.get("done", False), r["day"], r.get("time") or ""))
    return jsonify(restocks=rs, staff=STAFF, store=STORE)


@app.post("/admin/restock/add")
@admin_required
def admin_restock_add():
    day = request.form.get("day", "")
    if not DAY_RE.match(day):
        return jsonify(error="Pick the day of the restock."), 400
    when = request.form.get("time", "").strip()
    if when and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", when):
        return jsonify(error="Time must look like 15:30."), 400
    who = request.form.get("who", "")
    who = who if who in STAFF else ""
    repeat = "weekly" if request.form.get("repeat") == "weekly" else ""
    store = norm(request.form.get("store", ""))[:80] or STORE
    note = norm(request.form.get("note", ""))[:200]
    with _write_lock, DB() as db:
        items = []
        if request.form.get("use_list") == "1":
            items = [f"{i['qty']} × {i['name']}" for i in _shop_items(db) if not i.get("done")][:40]
        extra = norm(request.form.get("items", ""))[:300]
        if extra:
            items.append(extra)
        rs = _restocks(db)
        rs.append(dict(id=max([r["id"] for r in rs], default=0) + 1, day=day, time=when, who=who, store=store, note=note,
                       items=items, repeat=repeat, done=False, reminded=False, by=g.staff))
        put_setting(db, "restocks", json.dumps(rs[-200:]))
    return jsonify(ok=True)


@app.post("/admin/restock/done")
@admin_required
def admin_restock_done():
    try:
        rid = int(request.form.get("id", ""))
    except ValueError:
        abort(400)
    done = request.form.get("done") == "1"
    with _write_lock, DB() as db:
        rs = _restocks(db)
        r = next((x for x in rs if x["id"] == rid), None)
        if not r:
            abort(404)
        was = r.get("done")
        r["done"] = done
        if done and not was and r.get("repeat") == "weekly":          # schedule the next one a week later
            nxt = datetime.strptime(r["day"], "%Y-%m-%d").date() + timedelta(days=7)
            rs.append(dict(r, id=max(x["id"] for x in rs) + 1, day=nxt.isoformat(), done=False, reminded=False))
        put_setting(db, "restocks", json.dumps(rs))
    return jsonify(ok=True)


@app.post("/admin/restock/delete")
@admin_required
def admin_restock_delete():
    try:
        rid = int(request.form.get("id", ""))
    except ValueError:
        abort(400)
    with _write_lock, DB() as db:
        put_setting(db, "restocks", json.dumps([r for r in _restocks(db) if r["id"] != rid]))
    return jsonify(ok=True)


@app.post("/admin/order/<int:oid>/status")
@admin_required
def admin_status(oid):
    status = "done" if request.form.get("status") == "done" else "new"
    with _write_lock, DB() as db:
        for i in _ids_arg(oid):
            db.q("UPDATE orders SET status=?, fulfilled_at=? WHERE id=?",
                 (status, datetime.now(TZ).isoformat(timespec="seconds") if status == "done" else "", i))
    return redirect(url_for("admin"))


@app.post("/admin/order/<int:oid>/delete")
@admin_required
def admin_delete(oid):
    with _write_lock, DB() as db:
        for i in _ids_arg(oid):
            db.q("DELETE FROM orders WHERE id=?", (i,))
    return redirect(url_for("admin"))


if __name__ == "__main__":
    app.run(debug=True, port=int(os.environ.get("PORT", 5000)))
