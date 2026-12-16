import hashlib
import hmac
import io
import logging
import os
import secrets
import socket
import sqlite3
import re
import time
import unicodedata
import uuid
import zlib
from collections import Counter
from datetime import datetime, timezone
from functools import wraps
from urllib.parse import urlencode, urlparse
from xml.sax.saxutils import escape as xml_escape

from markupsafe import Markup, escape
from werkzeug.exceptions import ClientDisconnected
from flask import (
    Flask, render_template, request, redirect, url_for,
    session, send_from_directory, flash, abort, jsonify, g, Response
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename
from PIL import Image as PILImage, ImageChops, ImageOps
from PIL.ExifTags import TAGS

from backup import start_scheduler as start_backup_scheduler
from storage import storage_from_env

# ---------------------------------------------------------------------------
# Configuration
#
# DATA_DIR holds the database file (and, when NOT using Cloudflare R2, the
# photos and thumbnails too). Locally it defaults to a "data" folder next to
# this file. In production it points at a small persistent disk (README.md).
#
# Run locally with GALLERY_DEV=1 to skip the production safety checks.
# ---------------------------------------------------------------------------
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
UPLOAD_FOLDER = os.path.join(DATA_DIR, "uploads")
THUMB_FOLDER = os.path.join(DATA_DIR, "thumbnails")
TMP_FOLDER = os.path.join(DATA_DIR, "tmp")   # uploads are staged here first
DB_PATH = os.path.join(DATA_DIR, "gallery.db")

IS_DEV = os.environ.get("GALLERY_DEV") == "1"

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}
THUMB_SIZE = (500, 500)
PER_PAGE = 24

# Photos are shrunk before they go to R2 (storage is the main running cost).
# Only photos whose longest side is above MAX_IMAGE_PX are downscaled and
# re-encoded (4K is plenty for zooming on a screen); smaller photos are only
# packed losslessly and keep every pixel. See optimize_image().
MAX_IMAGE_PX = int(os.environ.get("MAX_IMAGE_PX", "3840"))
JPEG_QUALITY = int(os.environ.get("JPEG_QUALITY", "92"))
# 4:2:0 is what cameras use and looks identical on photos. "4:4:4" keeps the
# finest colour edges but makes files roughly 30-50% bigger.
JPEG_SUBSAMPLING = {"4:4:4": 0, "4:2:2": 1, "4:2:0": 2}.get(
    os.environ.get("JPEG_SUBSAMPLING", "4:2:0"), 2)

# --- Security settings ------------------------------------------------------
LOGIN_MAX_FAILS = 5            # wrong passwords allowed ...
LOGIN_WINDOW_SECONDS = 15 * 60  # ... per IP address within this window
COMMENT_MAX = 5                # comments allowed ...
COMMENT_WINDOW_SECONDS = 10 * 60  # ... per IP address within this window

# Set TRUST_CLOUDFLARE=1 when the site sits behind Cloudflare, so the real
# visitor IP is read from the CF-Connecting-IP header (needed for the rate
# limits to work per visitor instead of per proxy).
TRUST_CLOUDFLARE = os.environ.get("TRUST_CLOUDFLARE") == "1"

# Optional: a secret that Cloudflare adds to every request (see OPSAETNING.md).
# When set, requests without it are refused, so nobody can bypass Cloudflare's
# protection by calling the server directly.
ORIGIN_SECRET = os.environ.get("ORIGIN_SECRET", "").strip()


def _load_secrets():
    secret_key = os.environ.get("SECRET_KEY", "").strip()
    password_hash = os.environ.get("ADMIN_PASSWORD_HASH", "").strip()

    if IS_DEV:
        if not secret_key:
            secret_key = secrets.token_hex(32)  # sessions reset on restart
        if not password_hash:
            plain = os.environ.get("UPLOAD_PASSWORD", "sgb73gzw")
            print(f"[dev] No ADMIN_PASSWORD_HASH set - using password '{plain}'")
            password_hash = generate_password_hash(plain, method="pbkdf2")
        return secret_key, password_hash

    problems = []
    if len(secret_key) < 32 or secret_key == "change-this-secret-key":
        problems.append("SECRET_KEY must be set to a long random string (32+ characters)")
    if not password_hash:
        problems.append("ADMIN_PASSWORD_HASH must be set (create it with tools/make_password_hash.py)")
    if problems:
        raise RuntimeError(
            "Refusing to start without secure settings:\n  - " + "\n  - ".join(problems)
            + "\n(For local testing only, start with GALLERY_DEV=1.)"
        )
    return secret_key, password_hash


SECRET_KEY, ADMIN_PASSWORD_HASH = _load_secrets()

app = Flask(__name__)
app.config.update(
    SECRET_KEY=SECRET_KEY,
    MAX_CONTENT_LENGTH=int(os.environ.get("MAX_UPLOAD_MB", "50")) * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=not IS_DEV,
    PERMANENT_SESSION_LIFETIME=7 * 24 * 3600,  # stay logged in for a week
    SEND_FILE_MAX_AGE_DEFAULT=365 * 24 * 3600,  # file names are unique & immutable
)

# Public address of the site, e.g. https://galleri.example.dk (no trailing
# slash). Used for canonical links, the sitemap and robots.txt, which must
# contain full https:// addresses. If empty, the address of the current request
# is used - but behind a proxy that can come out as http://, so set it in production.
SITE_URL = os.environ.get("SITE_URL", "").strip().rstrip("/")

# The ONE address search engines should see: https, no "www". Every canonical
# link, sitemap and robots.txt address is built from it, and requests to
# www.<host> or the bare *.fly.dev address are sent here with a 301.
CANONICAL_HOST = (urlparse(SITE_URL).hostname or os.environ.get("CANONICAL_HOST", "b12ble.com")).lower()
CANONICAL_HOST = CANONICAL_HOST[4:] if CANONICAL_HOST.startswith("www.") else CANONICAL_HOST
CANONICAL_ORIGIN = f"https://{CANONICAL_HOST}"

# Optional contact email. If left empty, the "Contact us" link is hidden.
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "").strip()

# Shown to Google Images as who took / owns the photos (see /license).
# PHOTOGRAPHER_NAME is optional; without it only the site name is credited.
PHOTOGRAPHER_NAME = os.environ.get("PHOTOGRAPHER_NAME", "").strip()
PHOTO_CREDIT = os.environ.get("PHOTO_CREDIT", "").strip() or PHOTOGRAPHER_NAME or "Vehicle Gallery (b12ble.com)"

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(TMP_FOLDER, exist_ok=True)

# Where the photo files live: local folders, or Cloudflare R2 (see storage.py).
app.logger.setLevel(logging.INFO)
storage = storage_from_env(UPLOAD_FOLDER, THUMB_FOLDER)

# Fixed vehicle categories shown as tiles on the homepage.
CATEGORIES = [
    {"slug": "car", "label": "Cars", "emoji": "\U0001F697"},
    {"slug": "bus", "label": "Buses", "emoji": "\U0001F68C"},
    {"slug": "truck", "label": "Trucks", "emoji": "\U0001F69B"},
    {"slug": "tram", "label": "Trams", "emoji": "\U0001F68B"},
    {"slug": "train", "label": "Trains", "emoji": "\U0001F686"},
    {"slug": "misc", "label": "Misc", "emoji": "\U0001F5C2\uFE0F"},
]
CATEGORY_MAP = {c["slug"]: c for c in CATEGORIES}


# ---------------------------------------------------------------------------
# Database helpers (plain sqlite3 - no ORM needed for something this small)
# ---------------------------------------------------------------------------
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL lets visitors read while someone writes (e.g. the visit counter or
    # an upload), which matters with several gunicorn workers.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def column_exists(conn, table, column):
    cols = [row["name"] for row in conn.execute(f"PRAGMA table_info({table})")]
    return column in cols


def init_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS albums (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS images (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            tags TEXT NOT NULL DEFAULT '',
            filename TEXT NOT NULL,
            thumbnail TEXT NOT NULL,
            uploaded_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            image_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            comment TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS site_stats (
            key TEXT PRIMARY KEY,
            value INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("INSERT OR IGNORE INTO site_stats (key, value) VALUES ('total_visits', 0)")
    # "Real visitors": human page views per day (see api_hit). No IP addresses
    # are stored - a visitor is a daily-changing hash, so it can't be followed
    # from one day to the next.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS daily_views (
            day TEXT NOT NULL, path TEXT NOT NULL, country TEXT NOT NULL,
            views INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (day, path, country)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS daily_visitors (
            day TEXT NOT NULL, visitor TEXT NOT NULL, country TEXT NOT NULL,
            PRIMARY KEY (day, visitor)
        )
    """)
    # Every counting request with the verdict, kept 30 days, so it can be
    # seen what was filtered out as bots and why. No IP address is stored.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS hit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            day TEXT NOT NULL, path TEXT NOT NULL, country TEXT NOT NULL,
            tz TEXT NOT NULL DEFAULT '', lang TEXT NOT NULL DEFAULT '',
            seconds INTEGER NOT NULL DEFAULT 0, ua TEXT NOT NULL DEFAULT '',
            counted INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hit_log_day ON hit_log(day, counted)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS daily_refs (
            day TEXT NOT NULL, host TEXT NOT NULL, views INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (day, host)
        )
    """)
    # A text the owner writes for a topic page (/tag/<slug>): what the photos
    # show, history, background. Topic pages with real text are what search
    # engines are most likely to index.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS topic_texts (
            slug TEXT PRIMARY KEY,
            body TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tag_cache (
            category TEXT PRIMARY KEY,
            n_images INTEGER NOT NULL,
            tags TEXT NOT NULL
        )
    """)
    # Remembers failed logins / posted comments per IP for the rate limits.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rate_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            ip TEXT NOT NULL,
            ts REAL NOT NULL
        )
    """)

    # Migrations: add columns that didn't exist in earlier versions of this
    # app. Each check runs every startup and is a no-op once applied, so
    # upgrading an existing site never loses data.
    if not column_exists(conn, "images", "album_id"):
        conn.execute("ALTER TABLE images ADD COLUMN album_id INTEGER REFERENCES albums(id)")
    if not column_exists(conn, "images", "category"):
        conn.execute("ALTER TABLE images ADD COLUMN category TEXT NOT NULL DEFAULT 'misc'")
    if not column_exists(conn, "images", "caption"):
        conn.execute("ALTER TABLE images ADD COLUMN caption TEXT NOT NULL DEFAULT ''")
    if not column_exists(conn, "images", "photo_taken_date"):
        conn.execute("ALTER TABLE images ADD COLUMN photo_taken_date TEXT")
    if not column_exists(conn, "images", "views"):
        conn.execute("ALTER TABLE images ADD COLUMN views INTEGER NOT NULL DEFAULT 0")
    if not column_exists(conn, "images", "content_hash"):
        # SHA-256 of the ORIGINAL file the uploader chose (computed in the
        # browser). The same file can't be uploaded twice - e.g. when a retry
        # follows an upload the server had already saved.
        conn.execute("ALTER TABLE images ADD COLUMN content_hash TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_images_content_hash ON images(content_hash)")

    # A photo can belong to several albums. image_albums is the source of
    # truth; images.album_id stays as the "main album" (first one), which keeps
    # the upload form and older data working. The backfill only runs when the
    # table is first created, so later edits are never overwritten.
    had_image_albums = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'image_albums'"
    ).fetchone() is not None
    conn.execute("""
        CREATE TABLE IF NOT EXISTS image_albums (
            image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
            album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
            PRIMARY KEY (image_id, album_id)
        )
    """)
    if not had_image_albums:
        conn.execute(
            "INSERT OR IGNORE INTO image_albums (image_id, album_id) "
            "SELECT id, album_id FROM images WHERE album_id IS NOT NULL"
        )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_image_albums_album ON image_albums(album_id, image_id)")

    # Indexes keep category pages, album pages, prev/next and comment lookups
    # fast when the collection grows to tens of thousands of photos.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_images_category_id ON images(category, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_images_taken ON images(photo_taken_date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_images_album ON images(album_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_comments_image ON comments(image_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rate_events ON rate_events(kind, ip, ts)")

    setup_search_index(conn)
    setup_tag_index(conn)

    conn.commit()
    conn.close()


# Fast word search (SQLite FTS5). Each photo's title, tags, caption and album
# names are kept in `images_fts`; database triggers keep it up to date whenever
# a photo or album changes, by this app or by any tool. A search term matches
# words that START with it ("volv" finds "Volvo"), which is also what
# type-ahead suggestions need later. If this SQLite has no FTS5, search falls
# back to the old (slower) LIKE search.
FTS_OK = False


def setup_search_index(conn):
    global FTS_OK
    try:
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS images_fts USING fts5(
                title, tags, caption, albums,
                tokenize = 'unicode61 remove_diacritics 2', prefix = '2 3 4')
        """)
    except sqlite3.OperationalError:
        FTS_OK = False
        return
    albums_of = ("(SELECT COALESCE(group_concat(a.name, ' '), '') FROM image_albums ia "
                 "JOIN albums a ON a.id = ia.album_id WHERE ia.image_id = {id})")
    triggers = {
        "images_fts_ai": f"""AFTER INSERT ON images BEGIN
            INSERT INTO images_fts(rowid, title, tags, caption, albums)
            VALUES (new.id, new.title, new.tags, new.caption, {albums_of.format(id="new.id")}); END""",
        "images_fts_au": f"""AFTER UPDATE OF title, tags, caption ON images BEGIN
            UPDATE images_fts SET title = new.title, tags = new.tags, caption = new.caption
            WHERE rowid = new.id; END""",
        "images_fts_ad": """AFTER DELETE ON images BEGIN
            DELETE FROM images_fts WHERE rowid = old.id; END""",
        "images_fts_ia_i": f"""AFTER INSERT ON image_albums BEGIN
            UPDATE images_fts SET albums = {albums_of.format(id="new.image_id")}
            WHERE rowid = new.image_id; END""",
        "images_fts_ia_d": f"""AFTER DELETE ON image_albums BEGIN
            UPDATE images_fts SET albums = {albums_of.format(id="old.image_id")}
            WHERE rowid = old.image_id; END""",
        "images_fts_alb_u": f"""AFTER UPDATE OF name ON albums BEGIN
            UPDATE images_fts SET albums = {albums_of.format(id="images_fts.rowid")}
            WHERE rowid IN (SELECT image_id FROM image_albums WHERE album_id = new.id); END""",
    }
    for name, body in triggers.items():
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {body}")
    # Fill (or refill, if it ever got out of step) from the photos table.
    have = conn.execute("SELECT COUNT(*) FROM images_fts").fetchone()[0]
    want = conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
    if have != want:
        conn.execute("DELETE FROM images_fts")
        conn.execute(f"""INSERT INTO images_fts(rowid, title, tags, caption, albums)
            SELECT id, title, tags, caption, {albums_of.format(id="images.id")} FROM images""")
    FTS_OK = True



# Topic pages (/tag/arriva): one row per photo and tag in image_tags. SQLite
# triggers can't split the comma-separated tags themselves, so they only mark
# a photo as changed (tag_dirty) - whether it was changed by this app or by a
# tool - and refresh_tag_index() brings those photos up to date when tags are
# next needed. Deleting a photo removes its rows directly.
def setup_tag_index(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS image_tags (
            slug TEXT NOT NULL, image_id INTEGER NOT NULL, tag TEXT NOT NULL,
            PRIMARY KEY (slug, image_id)
        ) WITHOUT ROWID
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_image_tags_image ON image_tags(image_id)")
    conn.execute("CREATE TABLE IF NOT EXISTS tag_dirty (image_id INTEGER PRIMARY KEY)")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS image_tags_ai AFTER INSERT ON images BEGIN
        INSERT OR IGNORE INTO tag_dirty (image_id) VALUES (new.id); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS image_tags_au AFTER UPDATE OF tags ON images BEGIN
        INSERT OR IGNORE INTO tag_dirty (image_id) VALUES (new.id); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS image_tags_ad AFTER DELETE ON images BEGIN
        DELETE FROM image_tags WHERE image_id = old.id;
        DELETE FROM tag_dirty WHERE image_id = old.id; END""")
    has_rows = conn.execute("SELECT 1 FROM image_tags LIMIT 1").fetchone()
    if not has_rows:                       # first start (or emptied): index every photo
        conn.execute("INSERT OR IGNORE INTO tag_dirty (image_id) SELECT id FROM images")
    # The marked photos are indexed at the end of this file (warm_tag_index),
    # when everything the indexing needs (slugify ...) has been defined.


def split_tags(text):
    """'Arriva, Volvo 8900LE, arriva' -> [('arriva', 'Arriva'), ('volvo-8900le', 'Volvo 8900LE')]"""
    seen, out = set(), []
    for tag in (text or "").split(","):
        tag = " ".join(tag.split())
        if not tag:
            continue
        slug = slugify(tag, max_len=80)
        if slug == "photo" and tag.lower() != "photo":
            continue                        # nothing left after cleaning (e.g. only symbols)
        if slug not in seen:
            seen.add(slug)
            out.append((slug, tag))
    return out


_tag_cache_version = [0]


def refresh_tag_index(conn):
    """Re-index the photos marked in tag_dirty. Cheap when nothing changed."""
    changed = False
    while True:
        ids = [r[0] for r in conn.execute("SELECT image_id FROM tag_dirty LIMIT 2000")]
        if not ids:
            break
        marks = ",".join("?" * len(ids))
        rows = conn.execute(f"SELECT id, tags FROM images WHERE id IN ({marks})", ids).fetchall()
        conn.execute(f"DELETE FROM image_tags WHERE image_id IN ({marks})", ids)
        conn.executemany("INSERT OR IGNORE INTO image_tags (slug, image_id, tag) VALUES (?, ?, ?)",
                         [(slug, r[0], tag) for r in rows for slug, tag in split_tags(r[1])])
        conn.execute(f"DELETE FROM tag_dirty WHERE image_id IN ({marks})", ids)
        conn.commit()
        changed = True
    if changed:
        _tag_cache_version[0] += 1
        _topic_cache.clear()


_topic_cache = {}


def log_disk_space():
    """Say in the log how full the data volume is - a full volume stops the
    database (and so the whole site) from working."""
    try:
        import shutil
        u = shutil.disk_usage(DATA_DIR)
        pct = u.used * 100 / u.total
        msg = "Data volume %s: %.0f%% full (%.0f MB free of %.0f MB)" % (
            DATA_DIR, pct, u.free / 1e6, u.total / 1e6)
        (app.logger.error if pct >= 90 else app.logger.info)(
            msg + (" - FREE UP SPACE, the site stops working when it is full" if pct >= 90 else ""))
    except Exception:
        pass


log_disk_space()
try:
    init_db()
except Exception:
    # Never let the database set-up stop the website from starting (e.g. a
    # full disk: "database or disk is full"). Pages that only read keep
    # working; the error is in the log so the cause can be fixed.
    app.logger.exception("Database set-up at start-up failed - starting anyway")

# Daily automatic copy of the database to R2 (on by default in production,
# set AUTO_BACKUP=0 to turn it off).
if storage.kind == "r2" and os.environ.get("AUTO_BACKUP", "0" if IS_DEV else "1") == "1":
    start_backup_scheduler(DB_PATH, storage, app.logger)


# ---------------------------------------------------------------------------
# Security helpers: login, CSRF, rate limits
# ---------------------------------------------------------------------------
def client_ip():
    fly_ip = request.headers.get("Fly-Client-IP", "").strip()   # set by Fly's proxy
    if fly_ip and not TRUST_CLOUDFLARE:
        return fly_ip[:64]
    if TRUST_CLOUDFLARE:
        cf_ip = request.headers.get("CF-Connecting-IP", "").strip()
        if cf_ip:
            return cf_ip[:64]
    return (request.remote_addr or "unknown")[:64]


def rate_count(conn, kind, ip, window_seconds):
    row = conn.execute(
        "SELECT COUNT(*) FROM rate_events WHERE kind = ? AND ip = ? AND ts > ?",
        (kind, ip, time.time() - window_seconds),
    ).fetchone()
    return row[0]


def rate_record(conn, kind, ip):
    conn.execute(
        "INSERT INTO rate_events (kind, ip, ts) VALUES (?, ?, ?)", (kind, ip, time.time())
    )
    # Tidy up old entries now and then so the table stays tiny.
    if secrets.randbelow(50) == 0:
        conn.execute("DELETE FROM rate_events WHERE ts < ?", (time.time() - 24 * 3600,))
    conn.commit()


def csrf_token():
    token = session.get("_csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf"] = token
    return token


def safe_next_url(target):
    """Only allow redirects to pages on this same site (no open redirect)."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        parsed = urlparse(target)
        if not parsed.scheme and not parsed.netloc:
            return target
    return url_for("upload")


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


# ---------------------------------------------------------------------------
# Uploads that stop half-way. The server has a fixed number of worker threads;
# a request whose body stops arriving (laptop goes to sleep, Wi-Fi drops in
# the middle of an upload) used to keep its thread waiting for ever. With
# enough of those the whole site stopped answering. Now a request body that
# sends NOTHING for UPLOAD_IDLE_TIMEOUT seconds is given up: its thread is
# freed and the upload page shows the photo as failed so it can be retried.
# A slow upload that keeps sending is never cut off.
# ---------------------------------------------------------------------------
UPLOAD_IDLE_TIMEOUT = int(os.environ.get("UPLOAD_IDLE_TIMEOUT", "60"))


class _BodyIdleTimeout:
    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        sock = environ.get("gunicorn.socket")
        if sock is not None and environ.get("REQUEST_METHOD") in ("POST", "PUT", "PATCH"):
            try:
                sock.settimeout(UPLOAD_IDLE_TIMEOUT)
            except OSError:
                pass
        return self.wsgi_app(environ, start_response)


app.wsgi_app = _BodyIdleTimeout(app.wsgi_app)


@app.errorhandler(socket.timeout)
@app.errorhandler(ClientDisconnected)        # how werkzeug reports the time-out while reading a form
def body_stopped_arriving(_exc):
    app.logger.warning("Gave up on %s %s: nothing received for %s s", request.method, request.path,
                       UPLOAD_IDLE_TIMEOUT)
    resp = jsonify(ok=False, error="The upload stopped (nothing arrived for a minute).")
    resp.status_code = 408
    resp.headers["Connection"] = "close"
    return resp


@app.before_request
def redirect_to_canonical_host():
    """301 www.b12ble.com/... and xxx.fly.dev/... to https://b12ble.com/...
    (same path and query). http -> https is done by Fly (force_https)."""
    if IS_DEV or request.path == "/healthz":
        return None
    host = (request.host or "").split(":")[0].lower()
    if host == "www." + CANONICAL_HOST or host.endswith(".fly.dev"):
        target = CANONICAL_ORIGIN + request.full_path.rstrip("?")
        return redirect(target, code=301)
    return None


@app.before_request
def check_origin_secret():
    if not ORIGIN_SECRET or request.path == "/healthz":
        return None
    sent = request.headers.get("X-Origin-Secret", "")
    if not hmac.compare_digest(sent, ORIGIN_SECRET):
        abort(403)
    return None


@app.before_request
def csrf_protect():
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    if request.path == "/api/hit":      # anonymous page-view signal; changes nothing but a counter
        return None
    # Header first: the upload page sends the token there, so the (big) body
    # isn't read just to find it.
    sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token") or ""
    expected = session.get("_csrf", "")
    if not expected or not hmac.compare_digest(sent, expected):
        if request.path.startswith(("/upload/file", "/api/")):
            return jsonify(ok=False, error="Session expired. Reload the page and try again."), 400
        abort(400, description="The page expired. Go back, reload it and try again.")
    return None


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    img_src = "'self' data: blob:"
    if storage.kind == "r2":
        parsed = urlparse(storage.public_base)
        img_src += f" {parsed.scheme}://{parsed.netloc}"
    resp.headers.setdefault(
        "Content-Security-Policy",
        f"default-src 'self'; img-src {img_src}; "
        "style-src 'self' 'unsafe-inline'; "
        # Cloudflare Web Analytics: its script and where it reports to.
        "script-src 'self' 'unsafe-inline' https://static.cloudflareinsights.com; "
        "connect-src 'self' https://cloudflareinsights.com; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    # Pages contain per-visitor tokens - never let a shared cache (e.g. a CDN) keep them.
    if resp.mimetype == "text/html":
        resp.headers["Cache-Control"] = "private, no-cache"
    return resp


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def make_thumbnail(src_path, dst_path):
    with PILImage.open(src_path) as img:
        img = ImageOps.exif_transpose(img)  # respect phone/camera rotation
        icc = img.info.get("icc_profile")   # keep colours accurate
        img = img.convert("RGB")
        img.thumbnail(THUMB_SIZE, PILImage.Resampling.LANCZOS)
        save_args = {"quality": 85, "optimize": True, "progressive": True}
        if icc:
            save_args["icc_profile"] = icc
        img.save(dst_path, "JPEG", **save_args)


def _mozjpeg_pack(data):
    """Lossless re-pack of JPEG bytes (identical pixels, all metadata kept)."""
    try:
        import mozjpeg_lossless_optimization as mozjpeg
    except ImportError:
        return data
    return mozjpeg.optimize(data, mozjpeg.COPY_MARKERS.ALL)


def _downscale_jpeg(src_path):
    """Return JPEG bytes of the photo scaled to MAX_IMAGE_PX on its longest
    side (lossy, quality JPEG_QUALITY). Rotation is baked in, the colour
    profile and EXIF (camera, date ...) are kept, GPS position is dropped."""
    with PILImage.open(src_path) as img:
        keep_icc = img.mode in ("RGB", "L")
        icc = img.info.get("icc_profile") if keep_icc else None
        if img.format == "JPEG":
            img.draft("RGB", (MAX_IMAGE_PX, MAX_IMAGE_PX))
        img = ImageOps.exif_transpose(img)
        exif = img.getexif()
        exif.pop(0x8825, None)   # GPS
        exif.pop(274, None)      # orientation (already applied)
        img = img.convert("RGB")
        img.thumbnail((MAX_IMAGE_PX, MAX_IMAGE_PX), PILImage.Resampling.LANCZOS)
        buf = io.BytesIO()
        save_args = {"quality": JPEG_QUALITY, "subsampling": JPEG_SUBSAMPLING,
                     "optimize": True, "progressive": True}
        if icc:
            save_args["icc_profile"] = icc
        if len(exif):
            save_args["exif"] = exif.tobytes()
        img.save(buf, "JPEG", **save_args)
    return _mozjpeg_pack(buf.getvalue())


def optimize_image(src_path, dst_path, ext):
    """Make a photo smaller before it is stored. Returns True if a smaller
    file was written to dst_path; False means "store the upload untouched".

    - JPEG bigger than MAX_IMAGE_PX: downscaled to MAX_IMAGE_PX and re-encoded
      at JPEG_QUALITY (typically 60-75% smaller for camera files).
    - JPEG up to MAX_IMAGE_PX: lossless only (mozjpeg re-pack, identical
      pixels, all metadata kept, typically 5-15% smaller).
    - PNG: re-saved with maximum zlib compression, pixels verified identical.
    - everything else (GIF, WEBP, animated files): stored exactly as uploaded.
    A result that isn't smaller than the upload is never used.
    """
    original_size = os.path.getsize(src_path)

    if ext in ("jpg", "jpeg"):
        with PILImage.open(src_path) as probe:
            too_big = max(probe.size) > MAX_IMAGE_PX
        if too_big:
            out = _downscale_jpeg(src_path)
            if len(out) < original_size:
                with open(dst_path, "wb") as f:
                    f.write(out)
                return True
        with open(src_path, "rb") as f:
            out = _mozjpeg_pack(f.read())
        if len(out) >= original_size:
            return False
        with open(dst_path, "wb") as f:
            f.write(out)
        return True

    if ext == "png":
        with PILImage.open(src_path) as img:
            if getattr(img, "is_animated", False):
                return False
            img.load()
            args = {"optimize": True, "compress_level": 9}
            for key in ("icc_profile", "transparency", "dpi", "gamma"):
                if key in img.info:
                    args[key] = img.info[key]
            img.save(dst_path, "PNG", **args)
        if os.path.getsize(dst_path) >= original_size:
            return False
        with PILImage.open(src_path) as a, PILImage.open(dst_path) as b:
            same = a.mode == b.mode and a.size == b.size and ImageChops.difference(
                a.convert("RGBA"), b.convert("RGBA")).getbbox() is None
        return same

    return False


def extract_exif_date(path):
    """Return the photo's 'date taken' as 'YYYY-MM-DD', or None if the file
    has no usable EXIF date (e.g. a screenshot, or metadata stripped)."""
    try:
        with PILImage.open(path) as img:
            exif_data = None
            getexif_method = getattr(img, "_getexif", None)
            if getexif_method:
                exif_data = getexif_method()
            if not exif_data:
                exif = img.getexif()
                exif_data = dict(exif) if exif else None
            if not exif_data:
                return None
            for tag_id, value in exif_data.items():
                tag = TAGS.get(tag_id, tag_id)
                if tag in ("DateTimeOriginal", "DateTime"):
                    if isinstance(value, bytes):
                        value = value.decode(errors="ignore")
                    date_part = str(value).split(" ")[0]
                    parts = date_part.replace("-", ":").split(":")
                    if len(parts) == 3 and all(p.strip().isdigit() for p in parts):
                        y, m, d = parts
                        return f"{y}-{m}-{d}"
    except Exception:
        pass
    return None


def normalize_tags(raw_tags):
    """Turn 'Bus, Volvo ,  B10M,sweden' into a clean 'bus, volvo, b10m, sweden'."""
    parts = [t.strip().lower() for t in raw_tags.replace(";", ",").split(",")]
    parts = [p for p in parts if p]
    seen = set()
    result = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            result.append(p)
    return ", ".join(result)


def get_all_albums(conn):
    return conn.execute("SELECT * FROM albums ORDER BY name COLLATE NOCASE").fetchall()


def parse_album_id(raw_value):
    """Turn the album <select> value into an int id or None."""
    raw_value = (raw_value or "").strip()
    if not raw_value:
        return None
    try:
        return int(raw_value)
    except ValueError:
        return None


def parse_album_ids(conn, raw_values):
    """Turn the album checkboxes into a de-duplicated list of ids that exist."""
    ids = []
    for raw in raw_values or []:
        album_id = parse_album_id(raw)
        if album_id is not None and album_id not in ids:
            ids.append(album_id)
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    existing = {r["id"] for r in conn.execute(f"SELECT id FROM albums WHERE id IN ({marks})", ids)}
    return [i for i in ids if i in existing]


def get_albums_for_image(conn, image_id):
    return conn.execute(
        "SELECT albums.id, albums.name FROM image_albums "
        "JOIN albums ON albums.id = image_albums.album_id "
        "WHERE image_albums.image_id = ? ORDER BY albums.name COLLATE NOCASE",
        (image_id,),
    ).fetchall()


# --- Searching / browsing ---------------------------------------------------
IMAGES_FROM = "FROM images LEFT JOIN albums ON images.album_id = albums.id"


def fts_query(text):
    """User text -> FTS5 query: every word must match, each as a word start."""
    parts = []
    for word in text.lower().split()[:8]:
        word = re.sub(r"[^\w]+", " ", word, flags=re.UNICODE).strip()
        for piece in word.split():
            parts.append('"' + piece.replace('"', '""') + '"*')
    return " ".join(parts)


def build_filters(category=None, album_id=None, query=None):
    """WHERE clause (+ params) shared by the category page and prev/next."""
    where = ["1 = 1"]
    params = []
    if category:
        where.append("images.category = ?")
        params.append(category)
    if album_id:
        where.append(
            "EXISTS (SELECT 1 FROM image_albums ia "
            "WHERE ia.image_id = images.id AND ia.album_id = ?)"
        )
        params.append(album_id)
    if query and FTS_OK:
        match = fts_query(query)
        if match:
            where.append("images.id IN (SELECT rowid FROM images_fts WHERE images_fts MATCH ?)")
            params.append(match)
        else:
            where.append("0")
    elif query:
        for term in query.lower().split():
            where.append(
                "(LOWER(images.title) LIKE ? OR LOWER(images.tags) LIKE ? "
                "OR LOWER(images.caption) LIKE ? OR EXISTS ("
                "SELECT 1 FROM image_albums ia JOIN albums a ON a.id = ia.album_id "
                "WHERE ia.image_id = images.id AND LOWER(a.name) LIKE ?))"
            )
            params.extend([f"%{term}%"] * 4)
    return " AND ".join(where), params


_context_totals = {}


def get_neighbors(conn, image_id, category=None, album_id=None, query=None):
    """Previous/next photo and 'n of total' within the current browsing
    context (newest first). Uses small indexed queries instead of loading
    every id in the category - essential with tens of thousands of photos.
    Returns (prev_id, next_id, position, total)."""
    where, params = build_filters(category, album_id, query)
    # The albums join is only needed when the filter looks at album names.
    base = f"{IMAGES_FROM if 'albums.' in where else 'FROM images'} WHERE {where}"

    in_context = conn.execute(
        f"SELECT 1 {base} AND images.id = ?", params + [image_id]
    ).fetchone()
    if in_context is None:
        return None, None, 1, 1

    # "n of TOTAL": the total of a category is the same for every photo in it,
    # so it is counted once a minute instead of on every page view.
    key = (where, tuple(params))
    hit = _context_totals.get(key)
    if hit and hit[0] > time.time():
        total = hit[1]
    else:
        total = conn.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
        if len(_context_totals) > 500:
            _context_totals.clear()
        _context_totals[key] = (time.time() + 60, total)
    newer = conn.execute(
        f"SELECT COUNT(*) {base} AND images.id > ?", params + [image_id]
    ).fetchone()[0]
    prev_row = conn.execute(
        f"SELECT images.id {base} AND images.id > ? ORDER BY images.id ASC LIMIT 1",
        params + [image_id],
    ).fetchone()
    next_row = conn.execute(
        f"SELECT images.id {base} AND images.id < ? ORDER BY images.id DESC LIMIT 1",
        params + [image_id],
    ).fetchone()
    return (
        prev_row["id"] if prev_row else None,
        next_row["id"] if next_row else None,
        newer + 1,
        total,
    )


# Tag chips are worked out from every photo's tags; remember the result for a
# minute per category rather than recounting on every page view.
TAG_CACHE_SECONDS = 60
_tag_cache = {}


def invalidate_tag_cache():
    _tag_cache.clear()
    try:
        conn = get_db()
        conn.execute("DELETE FROM tag_cache")
        conn.commit()
        conn.close()
    except sqlite3.OperationalError:
        pass


def top_tags_for(conn, slug):
    """The 30 most used tags of a category. Counting needs every photo's tags,
    so the result is kept in memory for a minute AND saved in the database
    (so a restart doesn't make the first visitor wait). The saved copy is
    thrown away when photos change, and is ignored if the category's photo
    count no longer matches."""
    cached = _tag_cache.get(slug)
    if cached and cached[0] > time.time():
        return cached[1]
    n_images = conn.execute("SELECT COUNT(*) FROM images WHERE category = ?", (slug,)).fetchone()[0]
    try:
        row = conn.execute("SELECT n_images, tags FROM tag_cache WHERE category = ?", (slug,)).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row is not None and row["n_images"] == n_images:
        top = [t for t in row["tags"].split("\n") if t]
        _tag_cache[slug] = (time.time() + TAG_CACHE_SECONDS, top)
        return top
    counter = Counter()
    for r in conn.execute("SELECT tags FROM images WHERE category = ?", (slug,)):
        for t in (r["tags"] or "").split(","):
            t = t.strip()
            if t:
                counter[t] += 1
    top = sorted(t for t, _ in counter.most_common(30))
    _tag_cache[slug] = (time.time() + TAG_CACHE_SECONDS, top)
    try:
        conn.execute("INSERT OR REPLACE INTO tag_cache (category, n_images, tags) VALUES (?, ?, ?)",
                     (slug, n_images, "\n".join(top)))
        conn.commit()
    except sqlite3.OperationalError:
        pass
    return top


def utc_now_iso():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def format_display_date(iso_date):
    """'2024-06-12T...' -> '12 Jun 2024' (unambiguous for an international audience)."""
    if not iso_date:
        return ""
    try:
        parsed = datetime.strptime(iso_date[:10], "%Y-%m-%d")
        return parsed.strftime("%d %b %Y")
    except Exception:
        return iso_date[:10]


app.jinja_env.filters["fmtdate"] = format_display_date


# --- SEO helpers: URL slugs, alt texts, absolute URLs -----------------------
_SLUG_TRANSLIT = {"æ": "ae", "ø": "oe", "å": "aa", "ß": "ss", "đ": "d", "ł": "l"}


def slugify(text, max_len=60):
    """'Volvo B10M, Århus 1998' -> 'volvo-b10m-aarhus-1998'."""
    text = (text or "").lower()
    for src, dst in _SLUG_TRANSLIT.items():
        text = text.replace(src, dst)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    if len(text) > max_len:
        text = text[:max_len].rsplit("-", 1)[0] or text[:max_len]
    return text or "photo"


ALT_MAX_LEN = 125   # longer alt texts get cut off by screen readers and search engines
ALT_MAX_TAGS = 4


def image_alt(image):
    """'Title - tag1, tag2' built from the database row. Tags that are already
    part of the title are left out, so it doesn't say 'Volvo B10M - volvo, b10m'."""
    title = (image["title"] or "").strip()
    title_lower = title.lower()
    tags = []
    for tag in (image["tags"] or "").split(","):
        tag = tag.strip()
        if tag and tag.lower() not in title_lower and tag.lower() not in [t.lower() for t in tags]:
            tags.append(tag)
    alt = title
    used = 0
    for tag in tags[:ALT_MAX_TAGS]:
        candidate = f"{alt} - {tag}" if used == 0 else f"{alt}, {tag}"
        if len(candidate) > ALT_MAX_LEN:
            break
        alt, used = candidate, used + 1
    return alt


def image_url(image, **kwargs):
    """Clean URL of a photo page: /image/43418-volvo-b10m. Extra keyword
    arguments (cat=, q=, album=) become the query string, as before."""
    return url_for("image_detail", image_id=image["id"], slug=slugify(image["title"]),
                   **{k: v for k, v in kwargs.items() if v not in (None, "")})


def absolute_url(path_or_url):
    """Full https://... address for a path such as /albums."""
    if path_or_url.startswith(("http://", "https://")):
        return path_or_url
    return canonical_origin() + path_or_url


def canonical_origin():
    """https://b12ble.com - from SITE_URL if set (always https, never www),
    the address of the request while developing, otherwise CANONICAL_ORIGIN."""
    if SITE_URL:
        host = (urlparse(SITE_URL).netloc or SITE_URL).lower()
        host = host[4:] if host.startswith("www.") else host
        return f"https://{host}"
    if IS_DEV:
        return request.url_root.rstrip("/")
    return CANONICAL_ORIGIN


def image_link(image, cat=None, q=None, album=None):
    """href="..." for a link to a photo page. The href is ALWAYS the clean
    address (/image/43418-volvo-b10m), so search engines only ever see one URL
    per photo. Where Previous/Next should stay inside an album or a search,
    that context goes in data-ctx, and a small script in base.html adds it to
    the address when a person actually clicks the link. The photo's own
    category is the default context, so ?cat= is only needed with a search."""
    params = {}
    if album:
        params["album"] = album
    elif q and cat:
        params["cat"] = cat
        params["q"] = q
    attrs = f'href="{escape(image_url(image))}"'
    if params:
        attrs += f' data-ctx="?{escape(urlencode(params))}"'
    return Markup(attrs)


app.jinja_env.globals.update(image_alt=image_alt, image_url=image_url, image_link=image_link,
                             absolute_url=absolute_url, slugify=slugify)


# --- Photo URLs (local folders or Cloudflare R2) -----------------------------
def media_url(area, filename):
    public = storage.public_url(area, filename)
    if public:
        return public
    return url_for("media_file", area=area, filename=filename)


def thumb_url(thumbnail, filename=None):
    """URL of a thumbnail. (If a thumbnail could not be generated when the
    photo was uploaded, the original is used in its place.)"""
    if filename and thumbnail == filename:
        return media_url("uploads", filename)
    return media_url("thumbnails", thumbnail)


_static_versions = {}


@app.url_defaults
def add_static_version(endpoint, values):
    """Append ?v=<content hash> to /static/ URLs.

    Static files are cached for a year (see SEND_FILE_MAX_AGE_DEFAULT), so
    without this a browser/CDN keeps serving an old style.css after a deploy.
    With it, a changed file gets a new URL and is fetched again, while an
    unchanged file stays cached.
    """
    if endpoint != "static" or "filename" not in values:
        return
    name = values["filename"]
    version = _static_versions.get(name)
    if version is None:
        path = os.path.join(app.static_folder, name)
        try:
            with open(path, "rb") as f:
                version = hashlib.md5(f.read()).hexdigest()[:10]
        except OSError:
            return
        _static_versions[name] = version
    values["v"] = version



# With R2 the photos come from another host; telling the browser early lets it
# open that connection while the page is still loading.
if storage.kind == "r2":
    _origin = urlparse(storage.public_base)
    IMAGE_ORIGIN = f"{_origin.scheme}://{_origin.netloc}"
else:
    IMAGE_ORIGIN = ""


@app.context_processor
def inject_globals():
    return {
        "CONTACT_EMAIL": CONTACT_EMAIL,
        "PHOTO_CREDIT": PHOTO_CREDIT,
        "PHOTOGRAPHER_NAME": PHOTOGRAPHER_NAME,
        "tag_slug": lambda t: slugify(t, max_len=80),
        "CATEGORIES": CATEGORIES,
        "csrf_token": csrf_token,
        "media_url": media_url,
        "thumb_url": thumb_url,
        "image_origin": IMAGE_ORIGIN,
    }


# --- View counting ----------------------------------------------------------
# One view per visitor per photo/page per 24 hours, remembered in a small
# cookie ("seen"). Reloading a page does not raise the numbers. Not counted:
# the owner (logged in), search engines/bots, and non-GET requests (HEAD etc.).
VIEW_COOKIE = "seen"
VIEW_WINDOW = 24 * 3600          # seconds before the same visitor counts again
VIEW_COOKIE_MAX_ENTRIES = 120    # keeps the cookie well below the 4 KB browser limit
BOT_WORDS = ("bot", "crawl", "spider", "slurp", "preview", "facebookexternalhit",
             "curl", "wget", "python-requests", "headless", "phantom", "selenium",
             "puppeteer", "playwright", "scrapy", "httpclient", "go-http", "java/",
             "okhttp", "node-fetch", "axios", "lighthouse", "pingdom", "uptime")


def is_countable_visitor():
    if request.method not in ("GET", "POST") or session.get("logged_in"):
        return False
    ua = request.headers.get("User-Agent", "").lower()
    return bool(ua) and not any(word in ua for word in BOT_WORDS)


def _seen_views():
    """{key: unix time} of what this visitor has viewed within the window."""
    if not hasattr(g, "seen_views"):
        seen = {}
        now = time.time()
        raw = request.cookies.get(VIEW_COOKIE, "")
        for part in raw.split(",")[:VIEW_COOKIE_MAX_ENTRIES * 2]:
            key, _, stamp = part.partition(".")
            if not key or len(key) > 20 or not stamp.isdigit():
                continue
            if now - int(stamp) < VIEW_WINDOW:
                seen[key] = int(stamp)
        g.seen_views = seen
    return g.seen_views


def first_view(key):
    """True the first time this visitor views `key` within the window. The
    caller counts it only when this returns True."""
    if not is_countable_visitor():
        return False
    seen = _seen_views()
    if key in seen:
        return False
    seen[key] = int(time.time())
    g.seen_views_changed = True
    return True


@app.after_request
def remember_views(resp):
    if getattr(g, "seen_views_changed", False):
        newest = sorted(g.seen_views.items(), key=lambda kv: kv[1], reverse=True)
        value = ",".join(f"{k}.{t}" for k, t in newest[:VIEW_COOKIE_MAX_ENTRIES])
        resp.set_cookie(VIEW_COOKIE, value, max_age=VIEW_WINDOW, httponly=True,
                        samesite="Lax", secure=not IS_DEV)
    return resp


# Page views are counted by a tiny script in the page (see base.html) that
# tells the server "this page was shown" once the page has loaded. Scrapers
# that only download the HTML never run it, so they don't inflate the numbers.
HIT_PATH = re.compile(
    r"^(?:/|/albums|/albums/\d+|/category/[a-z0-9-]+|/image/(?P<image>\d+)(?:-[a-z0-9-]*)?)$")


@app.route("/api/hit", methods=["POST"])
def api_hit():
    """Called by the page (base.html) when a PERSON has used it: real scroll,
    mouse, touch or key AND at least ENGAGED_SECONDS with the page visible,
    in a browser that doesn't look automated. The server checks again
    (browser name, language, time zone against the country), then counts:
      - per-photo views and the old total (once per visitor per 24 hours)
      - "real visitors" per day: page views, unique visitors, country, and the
        website the visitor came from.
    Every request is written to hit_log with the verdict (kept 30 days)."""
    import json
    raw = (request.get_data(as_text=True) or "")[:1000]
    try:
        info = json.loads(raw) if raw.startswith("{") else {"p": raw}
    except ValueError:
        return "", 204
    if not isinstance(info, dict):
        return "", 204
    path = str(info.get("p", ""))[:300].split("?")[0].split("#")[0]
    m = HIT_PATH.match(path)
    if not m or session.get("logged_in"):
        return "", 204
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    country = (request.headers.get("CF-IPCountry", "") or "").strip().upper()[:2]
    if not re.fullmatch(r"[A-Z]{2}", country) or country in ("XX", "T1"):
        country = "??"
    tz = str(info.get("tz", ""))[:40]
    try:
        seconds = int(info.get("t", 0) or 0)
    except (TypeError, ValueError):
        seconds = 0

    reason = bot_reason(info, tz, country, seconds)
    image_id = m.group("image")
    try:
        conn = get_db()
        conn.execute(
            "INSERT INTO hit_log (day, path, country, tz, lang, seconds, ua, counted, reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (day, path, country, tz, str(info.get("lang", ""))[:20], max(0, min(seconds, 99999)),
             request.headers.get("User-Agent", "")[:200], 0 if reason else 1, reason))
        if secrets.randbelow(200) == 0:
            conn.execute("DELETE FROM hit_log WHERE day < date('now', '-30 days')")
        if not reason:
            if image_id and first_view(f"i{image_id}"):
                conn.execute("UPDATE images SET views = views + 1 WHERE id = ?", (int(image_id),))
            if first_view("p" + format(zlib.crc32(path.encode("utf-8")), "x")):
                conn.execute("UPDATE site_stats SET value = value + 1 WHERE key = 'total_visits'")
                conn.execute(
                    "INSERT INTO daily_views (day, path, country, views) VALUES (?, ?, ?, 1) "
                    "ON CONFLICT (day, path, country) DO UPDATE SET views = views + 1",
                    (day, path, country))
                conn.execute("INSERT OR IGNORE INTO daily_visitors (day, visitor, country) VALUES (?, ?, ?)",
                             (day, visitor_hash(day), country))
                ref = str(info.get("r", ""))[:100].lower().strip()
                if ref and re.fullmatch(r"[a-z0-9.-]+", ref) and \
                        ref.removeprefix("www.") != (CF_HOST or "").removeprefix("www."):
                    conn.execute(
                        "INSERT INTO daily_refs (day, host, views) VALUES (?, ?, 1) "
                        "ON CONFLICT (day, host) DO UPDATE SET views = views + 1", (day, ref))
        conn.commit()
        conn.close()
    except Exception:
        app.logger.exception("Could not count a page view")
    return "", 204


ENGAGED_SECONDS = 10

# Which countries fit a time zone's region ("Europe/...", "Asia/..." ...).
# Generous on purpose (border countries are in several lists); only a clear
# mismatch - e.g. an IP in Vietnam with a browser set to America/New_York,
# typical for bots renting home internet connections - is filtered out.
_TZ_REGIONS = {
    "Europe": "AD AL AT AX BA BE BG BY CH CY CZ DE DK EE ES FI FO FR GB GG GI GR HR HU IE IM IS IT JE "
              "LI LT LU LV MC MD ME MK MT NL NO PL PT RO RS RU SE SI SJ SK SM UA VA XK TR GE AM AZ KZ",
    "America": "AG AI AR AW BB BL BM BO BQ BR BS BZ CA CL CO CR CU CW DM DO EC FK GD GF GL GP GT GY HN "
               "HT JM KN KY LC MF MQ MS MX NI PA PE PM PR PY SR SV SX TC TT US UY VC VE VG VI",
    "Asia": "AE AF AM AZ BD BH BN BT CN CY GE HK ID IL IN IQ IR JO JP KG KH KP KR KW KZ LA LB LK MM MN "
            "MO MV MY NP OM PH PK PS QA RU SA SG SY TH TJ TL TM TR TW UZ VN YE EG",
    "Africa": "AO BF BI BJ BW CD CF CG CI CM CV DJ DZ EG EH ER ET GA GH GM GN GQ GW KE KM LR LS LY MA "
              "MG ML MR MU MW MZ NA NE NG RE RW SC SD SL SN SO SS ST SZ TD TG TN TZ UG YT ZA ZM ZW ES",
    "Australia": "AU", "Pacific": "AU NZ FJ PG NC PF WS TO VU SB KI FM MH PW NR TV CK NU AS GU MP US CL EC",
}
_TZ_REGIONS = {k: set(v.split()) for k, v in _TZ_REGIONS.items()}
_KNOWN_COUNTRIES = set().union(*_TZ_REGIONS.values())


def bot_reason(info, tz, country, seconds):
    """'' when this looks like a person, otherwise a short reason."""
    ua = request.headers.get("User-Agent", "")
    low = ua.lower()
    if not info.get("h"):
        return "no human activity"          # old pages cached before this change
    if not ua or any(word in low for word in BOT_WORDS):
        return "bot browser"
    if len(ua) < 20 or "mozilla/" not in low or not request.headers.get("Accept-Language"):
        return "not a normal browser"
    if seconds < ENGAGED_SECONDS:
        return f"left within {ENGAGED_SECONDS} s"
    if not tz or tz in ("UTC", "GMT") or tz.startswith("Etc/"):
        return "server time zone"
    region = tz.split("/")[0]
    if country in _KNOWN_COUNTRIES and region in _TZ_REGIONS and country not in _TZ_REGIONS[region]:
        return "time zone doesn't match country"
    return ""


def visitor_hash(day):
    """Anonymous id for 'unique visitors per day': changes every day and can't
    be turned back into an IP address."""
    raw = f"{SECRET_KEY}|{day}|{client_ip()}|{request.headers.get('User-Agent', '')}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# --- Slowing down scrapers ----------------------------------------------------
# One address may load this many pages per minute (photos and thumbnails are
# not pages and are not counted). Search-engine crawlers that identify
# themselves are let through; everything else gets "429 Too Many Requests"
# for a while. The counters live in memory (the app runs as one process).
PAGE_LIMIT_PER_MIN = int(os.environ.get("PAGE_LIMIT_PER_MIN", "90"))
SEARCH_LIMIT_PER_MIN = int(os.environ.get("SEARCH_LIMIT_PER_MIN", "20"))
GOOD_BOTS = ("googlebot", "bingbot", "duckduckbot", "applebot")
_page_hits = {}


@app.before_request
def slow_down_scrapers():
    if request.method not in ("GET", "HEAD") or session.get("logged_in"):
        return None
    if request.path.startswith(("/media", "/static", "/download", "/healthz", "/sitemap", "/robots.txt")):
        return None
    ua = request.headers.get("User-Agent", "").lower()
    if any(b in ua for b in GOOD_BOTS):
        return None
    now = time.time()
    ip = client_ip()
    kinds = [("page", PAGE_LIMIT_PER_MIN)]
    if request.args.get("q"):
        kinds.append(("search", SEARCH_LIMIT_PER_MIN))
    if len(_page_hits) > 5000:
        _page_hits.clear()
    for kind, limit in kinds:
        hits = [t for t in _page_hits.get((kind, ip), ()) if now - t < 60]
        if len(hits) >= limit:
            _page_hits[(kind, ip)] = hits
            resp = Response("Too many requests - please slow down.", status=429, mimetype="text/plain")
            resp.headers["Retry-After"] = "60"
            return resp
        hits.append(now)
        _page_hits[(kind, ip)] = hits
    return None


@app.route("/healthz")
def healthz():
    conn = get_db()
    conn.execute("SELECT 1").fetchone()
    conn.close()
    return "ok", 200, {"Content-Type": "text/plain"}


# ---------------------------------------------------------------------------
# Routes: search engines (robots.txt + XML sitemap)
#
# /sitemap.xml is an index that points at smaller sitemaps - Google allows at
# most 50,000 addresses per file, and the archive already has ~43,000 photos.
# Photos are cut into fixed chunks ordered by id, so new uploads only ever
# change the last file. Everything is built from the database on request, so
# there is nothing to regenerate by hand.
# ---------------------------------------------------------------------------
SITEMAP_CHUNK = 10000


def xml_response(body):
    resp = Response(body, mimetype="application/xml")
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@app.route("/robots.txt")
def robots_txt():
    lines = [
        "User-agent: *",
        "Disallow: /login",
        "Disallow: /logout",
        "Disallow: /upload",
        "Disallow: /stats",
        "Disallow: /download/",
        "Disallow: /api/",
        # Searches are not crawled - but an EMPTY q= (old links) is allowed.
        "Disallow: /*?q=",
        "Disallow: /*&q=",
        "Allow: /*?q=$",
        "Allow: /*?q=&",
        "Allow: /*&q=$",
        "Allow: /*&q=&",
        "Disallow: /comment/",
        "Disallow: /image/*/edit",
        "Disallow: /image/*/comment",
        "Disallow: /image/*/delete",
        # A photo page has ONE address; ?album= / ?cat= versions are only for
        # visitors' Previous/Next and are never linked for crawlers.
        "Disallow: /image/*?",
        "",
        f"Sitemap: {absolute_url('/sitemap.xml')}",
        "",
    ]
    return Response("\n".join(lines), mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap_index():
    conn = get_db()
    total = conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
    conn.close()
    chunks = max(1, (total + SITEMAP_CHUNK - 1) // SITEMAP_CHUNK)
    locs = [absolute_url("/sitemap-pages.xml")]
    locs += [absolute_url(f"/sitemap-images-{n}.xml") for n in range(1, chunks + 1)]
    body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "".join(f"  <sitemap><loc>{xml_escape(loc)}</loc></sitemap>\n" for loc in locs)
            + "</sitemapindex>\n")
    return xml_response(body)


@app.route("/sitemap-pages.xml")
def sitemap_pages():
    conn = get_db()
    albums = conn.execute(
        "SELECT DISTINCT album_id FROM image_albums ORDER BY album_id").fetchall()
    topics = all_topics(conn)
    conn.close()
    paths = ["/", "/albums", "/tags"]
    paths += [url_for("category_view", slug=c["slug"]) for c in CATEGORIES]
    paths += [url_for("album_detail", album_id=a["album_id"]) for a in albums]
    paths += [url_for("tag_page", slug=t["slug"]) for t in topics]
    body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "".join(f"  <url><loc>{xml_escape(absolute_url(p))}</loc></url>\n" for p in paths)
            + "</urlset>\n")
    return xml_response(body)


@app.route("/sitemap-images-<int:n>.xml")
def sitemap_images(n):
    if n < 1:
        abort(404)
    conn = get_db()
    rows = conn.execute(
        "SELECT id, title, filename FROM images ORDER BY id LIMIT ? OFFSET ?",
        (SITEMAP_CHUNK, (n - 1) * SITEMAP_CHUNK),
    ).fetchall()
    conn.close()
    if not rows and n > 1:
        abort(404)
    # Only <image:loc> is listed: Google ignores the old title/caption tags.
    # No <lastmod>: the table has no "edited" date, and a wrong lastmod is
    # worse than none.
    parts = ['<?xml version="1.0" encoding="UTF-8"?>\n'
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
             'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">\n']
    for r in rows:
        page = absolute_url(url_for("image_detail", image_id=r["id"], slug=slugify(r["title"])))
        photo = absolute_url(media_url("uploads", r["filename"]))
        parts.append(
            f"  <url><loc>{xml_escape(page)}</loc>"
            f"<image:image><image:loc>{xml_escape(photo)}</image:loc></image:image></url>\n")
    parts.append("</urlset>\n")
    return xml_response("".join(parts))


# ---------------------------------------------------------------------------
# Routes: homepage (category tiles)
# ---------------------------------------------------------------------------
@app.route("/")
def gallery():
    conn = get_db()
    tiles = []
    for cat in CATEGORIES:
        cover = conn.execute(
            "SELECT thumbnail, filename FROM images WHERE category = ? ORDER BY id DESC LIMIT 1",
            (cat["slug"],),
        ).fetchone()
        count = conn.execute(
            "SELECT COUNT(*) FROM images WHERE category = ?", (cat["slug"],)
        ).fetchone()[0]
        tiles.append({
            **cat,
            "cover_thumb": cover["thumbnail"] if cover else None,
            "cover_filename": cover["filename"] if cover else None,
            "count": count,
        })
    latest = conn.execute(
        """SELECT id, title, tags, thumbnail, filename, category
           FROM images ORDER BY id DESC LIMIT 8"""
    ).fetchall()
    album_count = conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
    conn.close()
    return render_template(
        "index.html", tiles=tiles, latest=latest, album_count=album_count,
        total_photos=sum(t["count"] for t in tiles),
    )


# ---------------------------------------------------------------------------
# Routes: category page (search + tag chips + grid)
# ---------------------------------------------------------------------------
@app.route("/category/<slug>")
def category_view(slug):
    if slug not in CATEGORY_MAP:
        abort(404)
    category = CATEGORY_MAP[slug]

    query = request.args.get("q", "").strip()
    page = max(1, request.args.get("page", 1, type=int))
    offset = (page - 1) * PER_PAGE

    where, params = build_filters(category=slug, query=query)

    conn = get_db()
    total = conn.execute(f"SELECT COUNT(*) FROM images WHERE {where}", params).fetchone()[0]
    rows = conn.execute(
        "SELECT images.*, albums.name AS album_name, "
        "(SELECT COUNT(*) FROM image_albums ia WHERE ia.image_id = images.id) AS album_total "
        f"{IMAGES_FROM} WHERE {where} "
        "ORDER BY images.id DESC LIMIT ? OFFSET ?",
        params + [PER_PAGE, offset],
    ).fetchall()
    top_tags = top_tags_for(conn, slug)
    conn.close()

    total_pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)

    return render_template(
        "category.html",
        category=category,
        images=rows,
        query=query,
        page=page,
        total_pages=total_pages,
        total=total,
        tags=top_tags,
    )


# ---------------------------------------------------------------------------
# Routes: topic pages (/tag/arriva) and the list of all topics (/tags)
# ---------------------------------------------------------------------------
MIN_TOPIC_PHOTOS = 3          # fewer photos: the page works but asks search engines not to index it
TOPIC_CACHE_SECONDS = 600
RELATED_PER_TOPIC = 6
RELATED_MAX_TOPIC_SIZE = 3000  # "bus", "denmark" ... are too general to be "related"


def topic_info(conn, slug):
    """Name, photo count, categories, years and related topics of one tag."""
    refresh_tag_index(conn)
    key = ("topic", slug)
    hit = _topic_cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    count = conn.execute("SELECT COUNT(*) FROM image_tags WHERE slug = ?", (slug,)).fetchone()[0]
    if not count:
        return None
    name = conn.execute("SELECT tag FROM image_tags WHERE slug = ? GROUP BY tag ORDER BY COUNT(*) DESC, tag "
                        "LIMIT 1", (slug,)).fetchone()[0]
    cats = conn.execute(
        "SELECT i.category, COUNT(*) FROM image_tags t JOIN images i ON i.id = t.image_id "
        "WHERE t.slug = ? GROUP BY i.category ORDER BY 2 DESC", (slug,)).fetchall()
    years = conn.execute(
        "SELECT MIN(substr(i.photo_taken_date, 1, 4)), MAX(substr(i.photo_taken_date, 1, 4)) "
        "FROM image_tags t JOIN images i ON i.id = t.image_id "
        "WHERE t.slug = ? AND i.photo_taken_date GLOB '[12][0-9][0-9][0-9]*'", (slug,)).fetchone()
    related = []
    if count <= 5000:      # co-occurring tags; skipped for huge tags to keep the page fast
        related = [{"slug": r[0], "name": r[1], "count": r[2]} for r in conn.execute(
            "SELECT t2.slug, MIN(t2.tag), COUNT(*) AS n FROM image_tags t1 "
            "JOIN image_tags t2 ON t2.image_id = t1.image_id AND t2.slug != t1.slug "
            "WHERE t1.slug = ? GROUP BY t2.slug HAVING n >= 2 ORDER BY n DESC LIMIT 16", (slug,))]
    info = {
        "slug": slug, "name": name, "count": count,
        "categories": [{"slug": c[0], "label": CATEGORY_MAP.get(c[0], {}).get("label", c[0]), "count": c[1]}
                       for c in cats],
        "years": (years[0], years[1]) if years and years[0] else None,
        "related": related,
    }
    _topic_cache[key] = (time.time() + TOPIC_CACHE_SECONDS, info)
    return info


def all_topics(conn, min_photos=MIN_TOPIC_PHOTOS):
    refresh_tag_index(conn)
    key = ("all", min_photos)
    hit = _topic_cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    rows = conn.execute(
        "SELECT slug, COUNT(*) AS n, MIN(tag) FROM image_tags GROUP BY slug HAVING n >= ? "
        "ORDER BY slug", (min_photos,)).fetchall()
    topics = [{"slug": r[0], "count": r[1], "name": r[2]} for r in rows]
    _topic_cache[key] = (time.time() + TOPIC_CACHE_SECONDS, topics)
    return topics


# How many photos of a category have a tag. Counting a broad tag ("bus",
# "denmark") means reading tens of thousands of rows, and every photo page
# needs a few such counts - on the small shared CPU that added up and slowed
# the whole site when crawlers walked through the photo pages. So each count
# is worked out once and kept: until photos are re-tagged/uploaded (the tag
# index version changes) and at most an hour.
_tag_count_cache = {"version": None, "until": 0, "data": {}}
TAG_COUNT_CACHE_SECONDS = 3600
TAG_COUNT_CACHE_MAX = 30000


def tag_count_in_category(conn, slug, category):
    cache = _tag_count_cache
    now = time.time()
    if cache["version"] != _tag_cache_version[0] or now > cache["until"] or len(cache["data"]) > TAG_COUNT_CACHE_MAX:
        cache.update(version=_tag_cache_version[0], until=now + TAG_COUNT_CACHE_SECONDS, data={})
    key = (slug, category)
    n = cache["data"].get(key)
    if n is None:
        n = conn.execute("SELECT COUNT(*) FROM image_tags x JOIN images j ON j.id = x.image_id "
                         "WHERE x.slug = ? AND j.category = ?", key).fetchone()[0]
        cache["data"][key] = n
    return n


def related_photos(conn, image):
    """Up to two 'more photos of ...' rows for a photo page: photos in the SAME
    category (a car page shows cars) sharing its most specific tags (fewest
    photos, but at least one other photo)."""
    refresh_tag_index(conn)
    category = image["category"]
    tags = [{"slug": r["slug"], "tag": r["tag"], "n": tag_count_in_category(conn, r["slug"], category)}
            for r in conn.execute("SELECT slug, tag FROM image_tags WHERE image_id = ?", (image["id"],))]
    usable = sorted([t for t in tags if 2 <= t["n"] <= RELATED_MAX_TOPIC_SIZE], key=lambda t: (t["n"], t["slug"]))
    if not usable:
        usable = sorted([t for t in tags if t["n"] >= 2], key=lambda t: t["n"])[:1]
    groups, shown = [], {image["id"]}
    for t in usable:
        if len(groups) == 2:
            break
        marks = ",".join("?" * len(shown))
        photos = conn.execute(
            f"SELECT i.id, i.title, i.tags, i.filename, i.thumbnail FROM image_tags x JOIN images i ON i.id = x.image_id "
            f"WHERE x.slug = ? AND i.category = ? AND i.id NOT IN ({marks}) ORDER BY i.id DESC LIMIT ?",
            (t["slug"], category, *shown, RELATED_PER_TOPIC)).fetchall()
        if not photos:
            continue
        shown.update(p["id"] for p in photos)
        groups.append({"slug": t["slug"], "name": t["tag"], "count": t["n"], "photos": photos,
                       "category": category})
    return groups


_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"]
_count_cache = {}


def _nice_date(value):
    """'2015-11-08T10:22:00' -> '8 November 2015'; None for anything unusable."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", value or "")
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1900 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{d} {_MONTHS[mo - 1]} {y}"


def _join(items):
    """['a'] -> 'a'; ['a', 'b'] -> 'a and b'; ['a', 'b', 'c'] -> 'a, b and c'."""
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _quoted(text):
    return "\u201c" + " ".join(text.split()) + "\u201d"


def category_count(conn, category):
    hit = _count_cache.get(category)
    if hit and hit[0] > time.time():
        return hit[1]
    n = conn.execute("SELECT COUNT(*) FROM images WHERE category = ?", (category,)).fetchone()[0]
    _count_cache[category] = (time.time() + 600, n)
    return n


def describe_photo(conn, image, albums, related):
    """A short, factual text about the photo - used only for search engines
    (meta description and the ImageObject JSON-LD), not shown on the page -
    built ONLY from what is stored
    for the photo (title, category, date taken, the photographer's own note,
    albums, tags) and from counts in the collection. A missing field simply
    leaves its sentence out - never 'None', empty quotes or loose commas.
    Returns a list of sentences."""
    cat = CATEGORY_MAP.get(image["category"])
    section = cat["label"] if cat else None
    title = " ".join((image["title"] or "").split())
    sentences = []

    n_in_cat = category_count(conn, image["category"]) if section else 0
    where = f"one of {n_in_cat:,} photos in the {section} section of Vehicle Gallery" if section and n_in_cat > 1 \
        else "a photo in Vehicle Gallery"
    where += ", a personal collection of vehicle photos"
    sentences.append(f"{_quoted(title)} is {where}." if title else f"This is {where}.")

    taken = _nice_date(image["photo_taken_date"])
    if taken:
        same_day = 0
        day = image["photo_taken_date"][:10]
        same_day = conn.execute(
            "SELECT COUNT(*) FROM images WHERE photo_taken_date >= ? AND photo_taken_date < ? AND id != ?",
            (day, day + "~", image["id"])).fetchone()[0]
        line = f"It was taken on {taken}"
        if same_day == 1:
            line += ", and one more photo in the collection was taken the same day"
        elif same_day > 1:
            line += f", and {same_day:,} more photos in the collection were taken the same day"
        sentences.append(line + ".")

    note = " ".join((image["caption"] or "").split())
    if note:
        sentences.append(f"The photographer's note reads: {_quoted(note)}.")

    names = [a["name"].strip() for a in albums if (a["name"] or "").strip()]
    if names:
        shown = names[:3] + ([f"{len(names) - 3} more"] if len(names) > 3 else [])
        word = "album" if len(names) == 1 else "albums"
        sentences.append(f"It is part of the {word} {_join([_quoted(n) for n in names[:3]] + shown[3:])}.")

    tags = [t for _, t in split_tags(image["tags"])]
    if tags:
        sentences.append(f"It is tagged {_join(tags[:8])}" + (f" and {len(tags) - 8} more" if len(tags) > 8 else "") + ".")

    if related:
        g = related[0]
        others = g["count"] - 1
        if others >= 1 and section:
            noun = "photo" if others == 1 else "photos"
            sentences.append(f"The {section} section has {others:,} other {noun} tagged {_quoted(g['name'])}.")
    return sentences


@app.route("/tag/<slug>")
def tag_page(slug):
    clean = slugify(slug, max_len=80)
    if clean != slug:
        return redirect(url_for("tag_page", slug=clean), code=301)
    page = max(1, request.args.get("page", 1, type=int))
    cat = request.args.get("cat", "").strip()
    conn = get_db()
    info = topic_info(conn, slug)
    if info is None:
        conn.close()
        abort(404)
    cat_counts = {c["slug"]: c["count"] for c in info["categories"]}
    if cat and cat not in cat_counts:
        conn.close()
        return redirect(url_for("tag_page", slug=slug))
    shown = cat_counts[cat] if cat else info["count"]
    pages = max(1, (shown + PER_PAGE - 1) // PER_PAGE)
    if page > pages:
        conn.close()
        return redirect(url_for("tag_page", slug=slug, cat=cat or None, page=pages if pages > 1 else None))
    where, params = "t.slug = ?", [slug]
    if cat:
        where += " AND i.category = ?"
        params.append(cat)
    images = conn.execute(
        f"SELECT i.* FROM image_tags t JOIN images i ON i.id = t.image_id WHERE {where} "
        "ORDER BY i.id DESC LIMIT ? OFFSET ?", (*params, PER_PAGE, (page - 1) * PER_PAGE)).fetchall()
    row = conn.execute("SELECT body FROM topic_texts WHERE slug = ?", (slug,)).fetchone()
    conn.close()
    text = row["body"] if row else ""
    # A category filter (?cat=car) is for visitors; search engines get the whole topic.
    return render_template("tag.html", topic=info, images=images, page=page, pages=pages, cat=cat,
                           text=text, paragraphs=text_paragraphs(text), max_text=MAX_TOPIC_TEXT,
                           shown=shown, cat_label=CATEGORY_MAP.get(cat, {}).get("label", ""),
                           indexable=info["count"] >= MIN_TOPIC_PHOTOS and not cat)


MAX_TOPIC_TEXT = 5000


def text_paragraphs(text):
    """Owner's plain text -> list of paragraphs (each a list of lines).
    A blank line starts a new paragraph; a single line break stays a line break."""
    paras = []
    for block in re.split(r"\n\s*\n", (text or "").replace("\r\n", "\n").strip()):
        lines = [" ".join(l.split()) for l in block.split("\n")]
        lines = [l for l in lines if l]
        if lines:
            paras.append(lines)
    return paras


@app.route("/tag/<slug>/text", methods=["POST"])
@login_required
def save_topic_text(slug):
    body = (request.form.get("body") or "").replace("\r\n", "\n").strip()[:MAX_TOPIC_TEXT]
    conn = get_db()
    if topic_info(conn, slug) is None:
        conn.close()
        abort(404)
    if body:
        conn.execute("INSERT INTO topic_texts (slug, body, updated_at) VALUES (?, ?, ?) "
                     "ON CONFLICT (slug) DO UPDATE SET body = excluded.body, updated_at = excluded.updated_at",
                     (slug, body, utc_now_iso()))
        flash("Description saved.")
    else:
        conn.execute("DELETE FROM topic_texts WHERE slug = ?", (slug,))
        flash("Description removed.")
    conn.commit()
    conn.close()
    return redirect(url_for("tag_page", slug=slug))


@app.route("/tags")
def tags_list():
    conn = get_db()
    topics = all_topics(conn)
    todo, written = [], 0
    if session.get("logged_in"):
        have = {r[0] for r in conn.execute("SELECT slug FROM topic_texts")}
        written = len(have)
        todo = sorted((t for t in topics if t["slug"] not in have), key=lambda t: -t["count"])[:30]
    conn.close()
    groups = {}
    for t in topics:
        first = t["slug"][0]
        groups.setdefault(first.upper() if first.isalpha() else "0-9", []).append(t)
    order = sorted(groups, key=lambda k: (k == "0-9", k))
    return render_template("tags.html", groups=[(k, groups[k]) for k in order], total=len(topics),
                           todo=todo, written=written)


@app.route("/license")
def license_page():
    return render_template("license.html")


# ---------------------------------------------------------------------------
# Routes: single image detail (with browsing, comments, EXIF date)
# ---------------------------------------------------------------------------
@app.route("/image/<int:image_id>", defaults={"slug": None})
@app.route("/image/<int:image_id>-<slug>")
def image_detail(image_id, slug):
    conn = get_db()
    row = conn.execute(f"""
        SELECT images.*, albums.name AS album_name
        {IMAGES_FROM}
        WHERE images.id = ?
    """, (image_id,)).fetchone()
    if row is None:
        conn.close()
        abort(404)

    # One address per photo: /image/43418 and a stale or misspelt slug (e.g.
    # after the title was edited) are sent permanently (301) to the current
    # /image/43418-title. ?cat=/?q=/?album= are kept so browsing still works.
    expected_slug = slugify(row["title"])
    if slug != expected_slug:
        conn.close()
        target = url_for("image_detail", image_id=image_id, slug=expected_slug)
        if request.query_string:
            target += "?" + request.query_string.decode("utf-8", "replace")
        return redirect(target, code=301)

    album_param = request.args.get("album", type=int)
    cat_param = request.args.get("cat")
    q_param = request.args.get("q", "").strip()

    if album_param:
        prev_id, next_id, position, total_in_context = get_neighbors(
            conn, image_id, album_id=album_param)
    elif cat_param:
        prev_id, next_id, position, total_in_context = get_neighbors(
            conn, image_id, category=cat_param, query=q_param)
    else:
        cat_param = row["category"]
        prev_id, next_id, position, total_in_context = get_neighbors(
            conn, image_id, category=cat_param)

    comments = conn.execute(
        "SELECT * FROM comments WHERE image_id = ? ORDER BY created_at ASC", (image_id,)
    ).fetchall()
    image_albums = get_albums_for_image(conn, image_id)
    related = related_photos(conn, row)
    about = describe_photo(conn, row, image_albums, related)
    next_full_url = None
    prev_image = next_image = None
    if prev_id:
        prev_image = conn.execute("SELECT id, title FROM images WHERE id = ?", (prev_id,)).fetchone()
    if next_id:
        next_image = conn.execute(
            "SELECT id, title, filename FROM images WHERE id = ?", (next_id,)).fetchone()
        if next_image:
            next_full_url = media_url("uploads", next_image["filename"])
    conn.close()

    # The list page this photo sits on (24 per page, newest first - the same
    # order as the category page), so "Back" returns to e.g. page 4, not page 1.
    back_page = (position - 1) // PER_PAGE + 1 if not album_param else 1

    return render_template(
        "detail.html",
        back_page=back_page,
        next_full_url=next_full_url,
        prev_image=prev_image,
        next_image=next_image,
        image=row,
        image_albums=image_albums,
        related=related,
        about=about,
        comments=comments,
        prev_id=prev_id,
        next_id=next_id,
        position=position,
        total_in_context=total_in_context,
        cat_param=cat_param,
        q_param=q_param,
        album_param=album_param,
        category_label=CATEGORY_MAP.get(row["category"], {}).get("label", row["category"]),
    )


@app.route("/image/<int:image_id>/comment", methods=["POST"])
def add_comment(image_id):
    conn = get_db()
    exists = conn.execute("SELECT id FROM images WHERE id = ?", (image_id,)).fetchone()
    if exists is None:
        conn.close()
        abort(404)

    honeypot = request.form.get("website", "").strip()
    name = (request.form.get("name", "").strip() or "Anonym")[:80]
    comment_text = request.form.get("comment", "").strip()[:2000]

    if not honeypot and comment_text:
        ip = client_ip()
        if rate_count(conn, "comment", ip, COMMENT_WINDOW_SECONDS) >= COMMENT_MAX:
            flash("You are posting too quickly - please wait a few minutes and try again.")
        else:
            rate_record(conn, "comment", ip)
            conn.execute(
                "INSERT INTO comments (image_id, name, comment, created_at) VALUES (?, ?, ?, ?)",
                (image_id, name, comment_text, utc_now_iso()),
            )
            conn.commit()
    conn.close()

    kwargs = {"image_id": image_id}
    if request.form.get("cat"):
        kwargs["cat"] = request.form.get("cat")
    if request.form.get("q"):
        kwargs["q"] = request.form.get("q")
    if request.form.get("album"):
        kwargs["album"] = request.form.get("album")
    return redirect(url_for("image_detail", **kwargs) + "#comments")


@app.route("/comment/<int:comment_id>/delete", methods=["POST"])
@login_required
def delete_comment(comment_id):
    conn = get_db()
    row = conn.execute("SELECT image_id FROM comments WHERE id = ?", (comment_id,)).fetchone()
    if row is None:
        conn.close()
        abort(404)
    conn.execute("DELETE FROM comments WHERE id = ?", (comment_id,))
    conn.commit()
    conn.close()
    flash("Comment deleted.")
    back = request.form.get("next", "")
    if back.startswith("/stats/comments") and "//" not in back:     # only back to our own list
        return redirect(back)
    return redirect(url_for("image_detail", image_id=row["image_id"]) + "#comments")


# ---------------------------------------------------------------------------
# Routes: albums
# ---------------------------------------------------------------------------
@app.route("/albums")
def albums_list():
    # Same search behaviour as the category pages: every word must match
    # (case-insensitive, partial words allowed).
    query = request.args.get("q", "").strip()
    where = ["1 = 1"]
    params = []
    for term in query.lower().split():
        where.append("LOWER(albums.name) LIKE ?")
        params.append(f"%{term}%")

    conn = get_db()
    albums = conn.execute(f"""
        SELECT albums.*,
               COUNT(image_albums.image_id) AS photo_count,
               (SELECT images.thumbnail FROM image_albums x
                JOIN images ON images.id = x.image_id
                WHERE x.album_id = albums.id
                ORDER BY x.image_id DESC LIMIT 1) AS cover_thumb,
               (SELECT images.filename FROM image_albums x
                JOIN images ON images.id = x.image_id
                WHERE x.album_id = albums.id
                ORDER BY x.image_id DESC LIMIT 1) AS cover_filename
        FROM albums
        LEFT JOIN image_albums ON image_albums.album_id = albums.id
        WHERE {" AND ".join(where)}
        GROUP BY albums.id
        ORDER BY albums.name COLLATE NOCASE
    """, params).fetchall()
    conn.close()
    return render_template("albums.html", albums=albums, query=query)


@app.route("/albums/new", methods=["POST"])
@login_required
def create_album():
    name = request.form.get("name", "").strip()
    if not name:
        flash("Please enter an album name.")
        return redirect(url_for("albums_list"))
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO albums (name, created_at) VALUES (?, ?)",
            (name, utc_now_iso()),
        )
        conn.commit()
        flash(f'Album "{name}" created.')
    except sqlite3.IntegrityError:
        flash(f'An album named "{name}" already exists.')
    conn.close()
    return redirect(url_for("albums_list"))


@app.route("/albums/<int:album_id>")
def album_detail(album_id):
    conn = get_db()
    album = conn.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
    if album is None:
        conn.close()
        abort(404)
    images = conn.execute(
        "SELECT images.* FROM images "
        "JOIN image_albums ia ON ia.image_id = images.id "
        "WHERE ia.album_id = ? ORDER BY images.id DESC", (album_id,)
    ).fetchall()
    conn.close()
    return render_template("album_detail.html", album=album, images=images)


@app.route("/albums/<int:album_id>/rename", methods=["POST"])
@login_required
def rename_album(album_id):
    name = request.form.get("name", "").strip()
    if not name:
        flash("Please enter an album name.")
        return redirect(url_for("album_detail", album_id=album_id))
    conn = get_db()
    try:
        conn.execute("UPDATE albums SET name = ? WHERE id = ?", (name, album_id))
        conn.commit()
        flash("Album renamed.")
    except sqlite3.IntegrityError:
        flash(f'An album named "{name}" already exists.')
    conn.close()
    return redirect(url_for("album_detail", album_id=album_id))


@app.route("/albums/<int:album_id>/delete", methods=["POST"])
@login_required
def delete_album(album_id):
    conn = get_db()
    conn.execute("DELETE FROM image_albums WHERE album_id = ?", (album_id,))
    # A photo whose main album was this one gets another of its albums (or none).
    conn.execute(
        "UPDATE images SET album_id = (SELECT MIN(album_id) FROM image_albums "
        "WHERE image_albums.image_id = images.id) WHERE album_id = ?", (album_id,))
    conn.execute("DELETE FROM albums WHERE id = ?", (album_id,))
    conn.commit()
    conn.close()
    flash("Album deleted. Its photos were kept, just unassigned.")
    return redirect(url_for("albums_list"))


# ---------------------------------------------------------------------------
# Routes: photo files
#
# With Cloudflare R2 the browser loads photos straight from R2 (media_url()
# returns an R2 address), so /media/... is only used for local storage.
# ---------------------------------------------------------------------------
@app.route("/media/<area>/<path:filename>")
def media_file(area, filename):
    if storage.kind != "local" or area not in ("uploads", "thumbnails"):
        abort(404)
    directory = UPLOAD_FOLDER if area == "uploads" else THUMB_FOLDER
    return send_from_directory(directory, filename)


@app.route("/download/<int:image_id>")
def download_image(image_id):
    conn = get_db()
    row = conn.execute(
        "SELECT title, filename FROM images WHERE id = ?", (image_id,)
    ).fetchone()
    conn.close()
    if row is None:
        abort(404)

    ext = os.path.splitext(row["filename"])[1].lower()
    download_name = (secure_filename(row["title"]) or "photo")[:80] + ext

    if storage.kind == "r2":
        try:
            return redirect(storage.download_url("uploads", row["filename"], download_name))
        except Exception:
            return redirect(storage.public_url("uploads", row["filename"]))
    return send_from_directory(
        UPLOAD_FOLDER, row["filename"], as_attachment=True, download_name=download_name
    )


# ---------------------------------------------------------------------------
# Routes: login / logout
# ---------------------------------------------------------------------------
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        ip = client_ip()
        conn = get_db()
        try:
            if rate_count(conn, "login_fail", ip, LOGIN_WINDOW_SECONDS) >= LOGIN_MAX_FAILS:
                flash("Too many wrong attempts. Please wait 15 minutes and try again.")
                return render_template("login.html"), 429

            password = request.form.get("password", "")
            if check_password_hash(ADMIN_PASSWORD_HASH, password):
                session.clear()  # fresh session after login
                session["logged_in"] = True
                session.permanent = True
                csrf_token()  # new CSRF token for the new session
                return redirect(safe_next_url(request.args.get("next")))

            rate_record(conn, "login_fail", ip)
        finally:
            conn.close()
        flash("Wrong password, try again.")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("gallery"))


# ---------------------------------------------------------------------------
# Routes: upload, edit, delete (password protected)
# ---------------------------------------------------------------------------
class _Stopwatch:
    """Tiny helper: seconds spent per named step of one upload (shown in the
    upload page and written to the server log, so slowness can be traced)."""
    def __init__(self):
        self.t0 = self.last = time.perf_counter()
        self.steps = {}

    def lap(self, name):
        now = time.perf_counter()
        self.steps[name] = self.steps.get(name, 0.0) + (now - self.last)
        self.last = now

    def skip(self):          # don't count the time since the last lap
        self.last = time.perf_counter()


def process_upload(file, thumb_file=None, exif_head=None):
    """Check ONE uploaded photo, make its thumbnail and put both files in
    storage (local folder or R2). Returns (info, error).

    The upload page normally shrinks the photo and makes the thumbnail in the
    visitor's own browser and sends them ready-made (thumb_file, plus the first
    bytes of the original in exif_head so the date taken can be read). Then
    this server only checks and stores them, which needs very little memory.
    Without thumb_file (old clients, PNG/GIF/WEBP) it does all the work itself."""
    if not file or not file.filename:
        return None, "No file received."
    if not allowed_file(file.filename):
        return None, "Unsupported file type (use JPG, PNG, GIF or WEBP)."

    ext = file.filename.rsplit(".", 1)[1].lower()
    unique_name = secure_filename(f"{uuid.uuid4().hex}.{ext}")
    thumb_name = f"{uuid.uuid4().hex}.jpg"
    tmp_path = os.path.join(TMP_FOLDER, unique_name)
    tmp_full = os.path.join(TMP_FOLDER, "opt_" + unique_name)
    tmp_thumb = os.path.join(TMP_FOLDER, thumb_name)
    tmp_head = os.path.join(TMP_FOLDER, "head_" + unique_name)
    prepared = bool(thumb_file and getattr(thumb_file, "filename", None) and ext in ("jpg", "jpeg"))
    stored = []
    watch = _Stopwatch()
    g.upload_watch = watch

    try:
        file.save(tmp_path)
        watch.lap("save")

        # Make sure it really is an image before we keep it.
        try:
            with PILImage.open(tmp_path) as probe:
                probe.verify()
        except Exception:
            return None, "That file doesn't look like a valid image."

        if prepared:
            try:
                thumb_file.save(tmp_thumb)
                with PILImage.open(tmp_thumb) as probe:
                    probe.verify()
            except Exception:
                return None, "The thumbnail doesn't look like a valid image."
            photo_taken_date = None
            if exif_head and getattr(exif_head, "filename", None):
                try:
                    exif_head.save(tmp_head)
                    photo_taken_date = extract_exif_date(tmp_head)
                except Exception:
                    photo_taken_date = None
            if not photo_taken_date:
                photo_taken_date = extract_exif_date(tmp_path)
        else:
            photo_taken_date = extract_exif_date(tmp_path)
        watch.lap("check")

        # Lossless size reduction. If it doesn't make the file smaller (or
        # anything goes wrong) the uploaded file is stored exactly as it came.
        full_path = tmp_path
        try:
            if not prepared and optimize_image(tmp_path, tmp_full, ext):
                full_path = tmp_full
        except Exception:
            app.logger.exception("Lossless optimization failed, storing original")
        watch.lap("optimize")

        thumb_ok = True
        if not prepared:
            try:
                make_thumbnail(full_path, tmp_thumb)
            except Exception:
                thumb_ok = False
        watch.lap("thumbnail")

        try:
            storage.put("uploads", unique_name, full_path)
            stored.append(("uploads", unique_name))
            if thumb_ok:
                storage.put("thumbnails", thumb_name, tmp_thumb)
                stored.append(("thumbnails", thumb_name))
            watch.lap("store")
        except Exception:
            app.logger.exception("Could not store uploaded photo")
            for area, name in stored:
                try:
                    storage.delete(area, name)
                except Exception:
                    pass
            return None, "Could not save the photo to storage. Please try again."

        return {
            "filename": unique_name,
            # If no thumbnail could be made, the original stands in for it.
            "thumbnail": thumb_name if thumb_ok else unique_name,
            "photo_taken_date": photo_taken_date,
        }, None
    finally:
        for leftover in (tmp_path, tmp_full, tmp_thumb, tmp_head):
            if os.path.exists(leftover):
                os.remove(leftover)


def delete_stored_files(filename, thumbnail):
    """Remove a photo's files from storage (never fails the request)."""
    try:
        storage.delete("uploads", filename)
        if thumbnail != filename:
            storage.delete("thumbnails", thumbnail)
    except Exception:
        app.logger.exception("Could not delete stored files %s / %s", filename, thumbnail)


def save_new_image(conn, file, title, caption, tags, category, album_ids, thumb_file=None, exif_head=None):
    """Validate and store ONE uploaded photo. `album_ids` is a list of album
    ids (the first one becomes the photo's main album). Returns (image_id, error)."""
    if not file or not file.filename:
        return None, "No file received."
    if not allowed_file(file.filename):
        return None, "Unsupported file type (use JPG, PNG, GIF or WEBP)."
    if category not in CATEGORY_MAP:
        return None, "Please choose a category."

    album_ids = parse_album_ids(conn, [str(a) for a in (album_ids or [])])   # only albums that exist
    album_id = album_ids[0] if album_ids else None

    title = (title or "").strip()[:200] or os.path.splitext(file.filename)[0][:200] or "Untitled"
    caption = (caption or "").strip()[:2000]
    tags = normalize_tags(tags or "")

    info, error = process_upload(file, thumb_file, exif_head)
    if error:
        return None, error

    try:
        cur = conn.execute(
            """INSERT INTO images
               (title, tags, filename, thumbnail, uploaded_at, album_id,
                category, caption, photo_taken_date)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (title, tags, info["filename"], info["thumbnail"],
             utc_now_iso(), album_id, category, caption,
             info["photo_taken_date"]),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO image_albums (image_id, album_id) VALUES (?, ?)",
            [(cur.lastrowid, a) for a in album_ids],
        )
        conn.commit()
    except Exception:
        delete_stored_files(info["filename"], info["thumbnail"])
        raise
    watch = getattr(g, "upload_watch", None)
    if watch:
        watch.lap("database")
    invalidate_tag_cache()
    return cur.lastrowid, None


@app.route("/upload")
@login_required
def upload():
    conn = get_db()
    albums = [{"id": a["id"], "name": a["name"]} for a in get_all_albums(conn)]
    conn.close()
    categories = [{"slug": c["slug"], "label": c["label"], "emoji": c["emoji"]} for c in CATEGORIES]
    return render_template("upload.html", albums_json=albums, categories_json=categories)


@app.route("/upload/file", methods=["POST"])
def upload_file():
    """Receives ONE photo from the bulk uploader (called once per photo)."""
    if not session.get("logged_in"):
        return jsonify(ok=False, error="You are logged out. Log in again, then retry."), 401

    # Several albums per photo: repeated "album_ids" fields. The old single
    # "album_id" field is still understood.
    raw_albums = request.form.getlist("album_ids") + request.form.getlist("album_id")
    content_hash = request.form.get("orig_sha", "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", content_hash):
        content_hash = None

    conn = get_db()
    if content_hash:
        same = conn.execute("SELECT id FROM images WHERE content_hash = ? ORDER BY id LIMIT 1",
                            (content_hash,)).fetchone()
        if same:
            conn.close()
            app.logger.info("upload skipped: same file as photo %s", same["id"])
            return jsonify(ok=True, id=same["id"], duplicate=True, timing={})
    try:
        image_id, error = save_new_image(
            conn,
            request.files.get("photo"),
            request.form.get("title", ""),
            request.form.get("caption", ""),
            request.form.get("tags", ""),
            request.form.get("category", "").strip(),
            [a for a in (parse_album_id(r) for r in raw_albums) if a is not None],
            request.files.get("thumb"),
            request.files.get("exifhead"),
        )
        if image_id and content_hash:
            conn.execute("UPDATE images SET content_hash = ? WHERE id = ?", (content_hash, image_id))
            conn.commit()
    finally:
        conn.close()

    watch = getattr(g, "upload_watch", None)
    timing = {k: round(v, 2) for k, v in watch.steps.items()} if watch else {}
    if watch:
        timing["total"] = round(time.perf_counter() - watch.t0, 2)
        app.logger.info("upload %s: %s", "ok" if not error else "FAILED", timing)

    if error:
        return jsonify(ok=False, error=error), 400
    return jsonify(ok=True, id=image_id, timing=timing)


@app.route("/api/albums", methods=["POST"])
def api_create_album():
    """Create an album from the uploader without leaving the page."""
    if not session.get("logged_in"):
        return jsonify(ok=False, error="You are logged out."), 401
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()[:120]
    if not name:
        return jsonify(ok=False, error="Please enter an album name."), 400

    conn = get_db()
    row = conn.execute("SELECT id, name FROM albums WHERE LOWER(name) = LOWER(?)", (name,)).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO albums (name, created_at) VALUES (?, ?)",
            (name, utc_now_iso()),
        )
        conn.commit()
        row = {"id": cur.lastrowid, "name": name}
    conn.close()
    return jsonify(ok=True, id=row["id"], name=row["name"])


@app.route("/image/<int:image_id>/edit", methods=["GET", "POST"])
@login_required
def edit_image(image_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
    if row is None:
        conn.close()
        abort(404)

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        caption = request.form.get("caption", "").strip()
        tags = normalize_tags(request.form.get("tags", ""))
        category = request.form.get("category", "").strip()
        album_ids = parse_album_ids(conn, request.form.getlist("album_ids"))
        # keep the current main album if it is still selected, otherwise the first one
        album_id = row["album_id"] if row["album_id"] in album_ids else (album_ids[0] if album_ids else None)
        file = request.files.get("photo")

        if not title:
            flash("Please give the photo a title.")
            conn.close()
            return redirect(url_for("edit_image", image_id=image_id))
        if category not in CATEGORY_MAP:
            flash("Please choose a category.")
            conn.close()
            return redirect(url_for("edit_image", image_id=image_id))

        filename = row["filename"]
        thumbnail = row["thumbnail"]
        photo_taken_date = row["photo_taken_date"]
        replaced = False

        if file and file.filename != "":
            info, error = process_upload(file)
            if error:
                flash(error)
                conn.close()
                return redirect(url_for("edit_image", image_id=image_id))
            filename = info["filename"]
            thumbnail = info["thumbnail"]
            photo_taken_date = info["photo_taken_date"]
            replaced = True

        conn.execute(
            """UPDATE images
               SET title = ?, caption = ?, tags = ?, category = ?, filename = ?,
                   thumbnail = ?, album_id = ?, photo_taken_date = ?
               WHERE id = ?""",
            (title, caption, tags, category, filename, thumbnail, album_id,
             photo_taken_date, image_id),
        )
        conn.execute("DELETE FROM image_albums WHERE image_id = ?", (image_id,))
        conn.executemany(
            "INSERT INTO image_albums (image_id, album_id) VALUES (?, ?)",
            [(image_id, a) for a in album_ids],
        )
        conn.commit()
        conn.close()

        # Only remove the old files once the database points at the new ones.
        if replaced:
            delete_stored_files(row["filename"], row["thumbnail"])
        invalidate_tag_cache()
        flash("Photo updated.")
        return redirect(url_for("image_detail", image_id=image_id))

    albums = get_all_albums(conn)
    selected_album_ids = {a["id"] for a in get_albums_for_image(conn, image_id)}
    conn.close()
    return render_template("edit.html", image=row, albums=albums, categories=CATEGORIES,
                           selected_album_ids=selected_album_ids)


@app.route("/image/<int:image_id>/delete", methods=["POST"])
@login_required
def delete_image(image_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
    if row:
        conn.execute("DELETE FROM comments WHERE image_id = ?", (image_id,))
        conn.execute("DELETE FROM image_albums WHERE image_id = ?", (image_id,))
        conn.execute("DELETE FROM images WHERE id = ?", (image_id,))
        conn.commit()
    conn.close()
    if row:
        delete_stored_files(row["filename"], row["thumbnail"])
        invalidate_tag_cache()
    flash("Photo deleted.")
    return redirect(url_for("gallery"))


# ---------------------------------------------------------------------------
# Routes: stats (private)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Visitor numbers from Cloudflare Web Analytics, shown on the stats page.
# Cloudflare counts real browsers and filters bots, which our own counter
# can't do well. Needs three Fly secrets:
#   CF_API_TOKEN   - API token with "Account Analytics: Read"
#   CF_ACCOUNT_ID  - the long id in the dashboard address
#   CF_SITE_TAG    - optional; without it the numbers are picked by host name
# Results are kept for 10 minutes so the API isn't asked on every view.
# ---------------------------------------------------------------------------
CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_SITE_TAG = os.environ.get("CF_SITE_TAG", "").strip()
CF_HOST = os.environ.get("CF_HOST", urlparse(SITE_URL).hostname or "b12ble.com").strip()
CF_CACHE_SECONDS = 600
_cf_cache = {}          # (start, end) -> (valid until, data)

# Periods offered on the stats page (days back from now).
CF_RANGES = [(1, "24 hours"), (7, "7 days"), (30, "30 days"), (90, "90 days"), (180, "6 months")]
CF_MAX_DAYS = 186


def _cf_query(account, site_filter, start, end, d1, d7, d30):
    """GraphQL text. Values are inlined (json-quoted) so no Cloudflare type
    names are needed. The three boxes are always 24h/7d/30d; the chart and
    lists use the chosen period start..end."""
    import json
    q = json.dumps

    def f(since, until=None):
        parts = ["{datetime_geq: %s}" % q(since)]
        if until:
            parts.append("{datetime_leq: %s}" % q(until))
        return "{AND: [%s, {OR: [%s]}]}" % (", ".join(parts), site_filter)
    p = f(start, end)
    return """{ viewer { accounts(filter: {accountTag: %s}) {
      day: rumPageloadEventsAdaptiveGroups(filter: %s, limit: 1) { count sum { visits } }
      week: rumPageloadEventsAdaptiveGroups(filter: %s, limit: 1) { count sum { visits } }
      month: rumPageloadEventsAdaptiveGroups(filter: %s, limit: 1) { count sum { visits } }
      period: rumPageloadEventsAdaptiveGroups(filter: %s, limit: 1) { count sum { visits } }
      daily: rumPageloadEventsAdaptiveGroups(filter: %s, limit: 200, orderBy: [date_ASC]) { count sum { visits } dimensions { date } }
      pages: rumPageloadEventsAdaptiveGroups(filter: %s, limit: 25, orderBy: [count_DESC]) { count dimensions { requestPath } }
      countries: rumPageloadEventsAdaptiveGroups(filter: %s, limit: 10, orderBy: [count_DESC]) { count sum { visits } dimensions { countryName } }
      referers: rumPageloadEventsAdaptiveGroups(filter: %s, limit: 10, orderBy: [count_DESC]) { count dimensions { refererHost } }
    } } }""" % (q(account), f(d1), f(d7), f(d30), p, p, p, p, p)


def cloudflare_configured():
    return bool(CF_API_TOKEN and CF_ACCOUNT_ID)


def _cf_iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def stats_period(args):
    """The period chosen on the stats page: ?days=N, or ?from=YYYY-MM-DD&to=YYYY-MM-DD.
    Returns (start, end, days_choice or None, from_text, to_text, label)."""
    from datetime import timedelta
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    f_txt, t_txt = args.get("from", "").strip(), args.get("to", "").strip()
    if f_txt or t_txt:
        try:
            start = datetime.strptime(f_txt, "%Y-%m-%d").replace(tzinfo=timezone.utc) if f_txt else now - timedelta(days=30)
            end = (datetime.strptime(t_txt, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1, seconds=-1)) if t_txt else now
            end = min(end, now)
            if start > end:
                start, end = end - timedelta(days=1), end
            start = max(start, end - timedelta(days=CF_MAX_DAYS))
            label = f"{start:%d %b %Y} - {end:%d %b %Y}"
            return start, end, None, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"), label
        except ValueError:
            pass
    days = args.get("days", 30, type=int)
    if days not in [d for d, _ in CF_RANGES]:
        days = 30
    start = now - timedelta(days=days)
    label = "last " + dict(CF_RANGES)[days]
    return start, now, days, start.strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d"), label


def fetch_cloudflare_stats(start=None, end=None):
    """{"ok": True, ...numbers...} or {"ok": False, "error": "..."}; never raises."""
    from datetime import timedelta
    if not cloudflare_configured():
        return {"ok": False, "error": "not configured"}
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    end = end or now
    start = start or end - timedelta(days=30)
    key = (start.strftime("%Y%m%d%H"), end.strftime("%Y%m%d%H"))
    hit = _cf_cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    import json
    import urllib.request
    if CF_SITE_TAG:
        site = "{siteTag: %s}" % json.dumps(CF_SITE_TAG)
    else:
        site = "{requestHost: %s}, {requestHost: %s}" % (json.dumps(CF_HOST), json.dumps("www." + CF_HOST))
    query = _cf_query(CF_ACCOUNT_ID, site, _cf_iso(start), _cf_iso(end), _cf_iso(now - timedelta(days=1)),
                      _cf_iso(now - timedelta(days=7)), _cf_iso(now - timedelta(days=30)))
    req = urllib.request.Request(
        "https://api.cloudflare.com/client/v4/graphql", data=json.dumps({"query": query}).encode(),
        method="POST", headers={"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode())
        if payload.get("errors"):
            raise RuntimeError("; ".join(e.get("message", "?") for e in payload["errors"])[:300])
        acc = payload["data"]["viewer"]["accounts"][0]

        def total(rows):
            row = rows[0] if rows else {}
            return {"views": row.get("count", 0), "visits": (row.get("sum") or {}).get("visits", 0)}

        data = {"ok": True, "day": total(acc["day"]), "week": total(acc["week"]),
                "month": total(acc["month"]), "period": total(acc["period"])}
        by_date = {r["dimensions"]["date"]: r for r in acc["daily"]}
        daily, d = [], start.date()
        while d <= end.date():                      # every day, also the empty ones
            r = by_date.get(d.isoformat())
            daily.append({"date": d.isoformat(), "views": r["count"] if r else 0,
                          "visits": r["sum"]["visits"] if r else 0})
            d += timedelta(days=1)
        data["daily"] = daily
        data["countries"] = [{"name": r["dimensions"]["countryName"] or "?", "views": r["count"],
                              "visits": r["sum"]["visits"]} for r in acc["countries"]]
        data["referers"] = [{"host": r["dimensions"]["refererHost"] or "(direct / none)", "views": r["count"]}
                            for r in acc["referers"]]
        data["pages"] = [{"path": r["dimensions"]["requestPath"], "views": r["count"]} for r in acc["pages"]]
    except Exception as exc:  # network, token, Cloudflare changes ...
        app.logger.warning("Cloudflare stats failed: %s", exc)
        data = {"ok": False, "error": str(exc)[:300]}
        _cf_cache[key] = (time.time() + 60, data)          # retry after a minute
        return data
    if len(_cf_cache) > 30:
        _cf_cache.clear()
    _cf_cache[key] = (time.time() + CF_CACHE_SECONDS, data)
    return data


def label_paths(conn, pages):
    """Readable names for Cloudflare's top pages (photo titles, categories)."""
    out = []
    for p in pages:
        path = p["path"] or "/"
        label = path
        m = re.match(r"^/image/(\d+)", path)
        if m:
            row = conn.execute("SELECT title FROM images WHERE id = ?", (int(m.group(1)),)).fetchone()
            label = row["title"] if row else path
        elif path.startswith("/category/"):
            cat = CATEGORY_MAP.get(path.split("/")[2])
            label = (cat["label"] if cat else path) + " (category)"
        elif path == "/":
            label = "Front page"
        elif path == "/albums":
            label = "Albums"
        out.append({**p, "label": label})
    return out


def real_visitor_stats(conn, start, end):
    """'Real visitors' (human page views counted by api_hit) for start..end,
    plus fixed boxes for today / 7 days / 30 days. Days are UTC dates."""
    from datetime import timedelta
    today = datetime.now(timezone.utc).date()
    d0, d1 = start.date().isoformat(), end.date().isoformat()

    def totals(a, b):
        views = conn.execute("SELECT COALESCE(SUM(views), 0) FROM daily_views WHERE day BETWEEN ? AND ?",
                             (a, b)).fetchone()[0]
        visitors = conn.execute("SELECT COUNT(*) FROM daily_visitors WHERE day BETWEEN ? AND ?",
                                (a, b)).fetchone()[0]
        return {"views": views, "visits": visitors}

    out = {
        "day": totals(today.isoformat(), today.isoformat()),
        "week": totals((today - timedelta(days=6)).isoformat(), today.isoformat()),
        "month": totals((today - timedelta(days=29)).isoformat(), today.isoformat()),
        "period": totals(d0, d1),
    }
    views_by_day = dict(conn.execute(
        "SELECT day, SUM(views) FROM daily_views WHERE day BETWEEN ? AND ? GROUP BY day", (d0, d1)).fetchall())
    visitors_by_day = dict(conn.execute(
        "SELECT day, COUNT(*) FROM daily_visitors WHERE day BETWEEN ? AND ? GROUP BY day", (d0, d1)).fetchall())
    daily, d = [], start.date()
    while d <= end.date():
        key = d.isoformat()
        daily.append({"date": key, "views": views_by_day.get(key, 0), "visits": visitors_by_day.get(key, 0)})
        d += timedelta(days=1)
    top = max([x["views"] for x in daily] or [1]) or 1
    out["daily"] = [{**x, "pct": round(x["views"] * 100 / top)} for x in daily]
    out["top"] = top
    pages = [{"path": r[0], "views": r[1]} for r in conn.execute(
        "SELECT path, SUM(views) AS v FROM daily_views WHERE day BETWEEN ? AND ? "
        "GROUP BY path ORDER BY v DESC LIMIT 25", (d0, d1))]
    out["pages"] = label_paths(conn, pages)
    out["countries"] = [{"name": country_label(r[0]), "visits": r[1]} for r in conn.execute(
        "SELECT country, COUNT(*) AS n FROM daily_visitors WHERE day BETWEEN ? AND ? "
        "GROUP BY country ORDER BY n DESC LIMIT 12", (d0, d1))]
    refs = [{"host": r[0], "views": r[1]} for r in conn.execute(
        "SELECT host, SUM(views) AS v FROM daily_refs WHERE day BETWEEN ? AND ? "
        "GROUP BY host ORDER BY v DESC LIMIT 10", (d0, d1))]
    out["referers"] = refs
    # What the bot filter threw away in the period, and why (hit_log keeps 30 days).
    out["filtered"] = [{"reason": r[0], "n": r[1]} for r in conn.execute(
        "SELECT reason, COUNT(*) AS n FROM hit_log WHERE counted = 0 AND day BETWEEN ? AND ? "
        "GROUP BY reason ORDER BY n DESC", (d0, d1))]
    out["filtered_total"] = sum(f["n"] for f in out["filtered"])
    out["filtered_countries"] = [{"name": country_label(r[0]), "n": r[1]} for r in conn.execute(
        "SELECT country, COUNT(*) AS n FROM hit_log WHERE counted = 0 AND day BETWEEN ? AND ? "
        "GROUP BY country ORDER BY n DESC LIMIT 8", (d0, d1))]
    out["ok"] = True
    return out


COUNTRY_NAMES = {
    "DK": "Denmark", "SE": "Sweden", "NO": "Norway", "DE": "Germany", "NL": "Netherlands",
    "GB": "United Kingdom", "US": "United States", "FI": "Finland", "IS": "Iceland",
    "FR": "France", "BE": "Belgium", "PL": "Poland", "ES": "Spain", "IT": "Italy",
    "AT": "Austria", "CH": "Switzerland", "CZ": "Czechia", "IE": "Ireland", "CA": "Canada",
    "AU": "Australia", "SG": "Singapore", "CN": "China", "IN": "India", "RU": "Russia",
    "JP": "Japan", "BR": "Brazil", "LT": "Lithuania", "LV": "Latvia", "EE": "Estonia",
    "HU": "Hungary", "PT": "Portugal", "GR": "Greece", "TR": "Turkey", "UA": "Ukraine",
    "HK": "Hong Kong", "KR": "South Korea", "ZA": "South Africa", "NZ": "New Zealand",
}


def country_label(code):
    if not code or code == "??":
        return "Unknown"
    return COUNTRY_NAMES.get(code, code)


@app.route("/stats")
@login_required
def stats():
    conn = get_db()
    visits_row = conn.execute("SELECT value FROM site_stats WHERE key = 'total_visits'").fetchone()
    total_visits = visits_row["value"] if visits_row else 0

    top_images = conn.execute(
        "SELECT * FROM images WHERE views > 0 ORDER BY views DESC, id DESC LIMIT 10"
    ).fetchall()

    per_category = []
    for cat in CATEGORIES:
        count = conn.execute(
            "SELECT COUNT(*) FROM images WHERE category = ?", (cat["slug"],)
        ).fetchone()[0]
        views_sum = conn.execute(
            "SELECT COALESCE(SUM(views), 0) FROM images WHERE category = ?", (cat["slug"],)
        ).fetchone()[0]
        per_category.append({**cat, "count": count, "views": views_sum})

    total_images = conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
    total_comments = conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
    new_comments = conn.execute("SELECT COUNT(*) FROM comments WHERE created_at >= ?",
                                (comments_new_since(),)).fetchone()[0]
    latest_comments = conn.execute(
        f"SELECT {COMMENT_FIELDS} FROM comments c LEFT JOIN images i ON i.id = c.image_id "
        "ORDER BY c.created_at DESC, c.id DESC LIMIT 3").fetchall()
    start, end, days, from_txt, to_txt, period_label = stats_period(request.args)
    real = real_visitor_stats(conn, start, end)
    cf = fetch_cloudflare_stats(start, end)
    if cf.get("ok"):
        cf = {**cf, "pages": label_paths(conn, cf["pages"])}
        top = max([d["views"] for d in cf["daily"]] or [1]) or 1
        cf["daily"] = [{**d, "pct": round(d["views"] * 100 / top)} for d in cf["daily"]]
        cf["top"] = top
    conn.close()

    return render_template(
        "stats.html",
        real=real,
        cf=cf,
        cf_configured=cloudflare_configured(),
        cf_ranges=CF_RANGES, cf_days=days, cf_from=from_txt, cf_to=to_txt, period_label=period_label,
        total_visits=total_visits,
        top_images=top_images,
        per_category=per_category,
        total_images=total_images,
        total_comments=total_comments,
        new_comments=new_comments,
        latest_comments=latest_comments,
        new_since=comments_new_since(),
    )


# ---------------------------------------------------------------------------
# Stats: every comment on the site in one list (newest first), with the photo
# it was written on, so a comment can be found among thousands of photos.
# ---------------------------------------------------------------------------
COMMENTS_PER_PAGE = 30
COMMENT_FIELDS = ("c.id, c.image_id, c.name, c.comment, c.created_at, "
                  "i.id AS photo_id, i.title, i.filename, i.thumbnail, i.category")


def comments_new_since(days=7):
    from datetime import timedelta
    return (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)).isoformat()


@app.route("/stats/comments")
@login_required
def stats_comments():
    query = " ".join(request.args.get("q", "").split())[:100]
    page = max(1, request.args.get("page", 1, type=int))
    where, params = "1", []
    for word in query.lower().split()[:6]:
        like = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where += (" AND (lower(c.name) LIKE ? ESCAPE '\\' OR lower(c.comment) LIKE ? ESCAPE '\\'"
                  " OR lower(COALESCE(i.title, '')) LIKE ? ESCAPE '\\')")
        params += [like, like, like]
    conn = get_db()
    total = conn.execute(f"SELECT COUNT(*) FROM comments c LEFT JOIN images i ON i.id = c.image_id WHERE {where}",
                         params).fetchone()[0]
    pages = max(1, (total + COMMENTS_PER_PAGE - 1) // COMMENTS_PER_PAGE)
    page = min(page, pages)
    rows = conn.execute(
        f"SELECT {COMMENT_FIELDS} FROM comments c LEFT JOIN images i ON i.id = c.image_id WHERE {where} "
        "ORDER BY c.created_at DESC, c.id DESC LIMIT ? OFFSET ?", (*params, COMMENTS_PER_PAGE, (page - 1) * COMMENTS_PER_PAGE)).fetchall()
    all_count = conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
    new_count = conn.execute("SELECT COUNT(*) FROM comments WHERE created_at >= ?",
                             (comments_new_since(),)).fetchone()[0]
    conn.close()
    return render_template("stats_comments.html", comments=rows, total=total, all_count=all_count,
                           new_count=new_count, page=page, pages=pages, query=query,
                           new_since=comments_new_since(), here=request.full_path.rstrip("?"))


def warm_tag_index():
    """Index changed photos once at start-up. Never stops the site from
    starting: if it fails, it is retried when a topic page is opened."""
    try:
        conn = get_db()
        refresh_tag_index(conn)
        conn.close()
    except Exception:
        app.logger.exception("Could not build the topic index at start-up")


warm_tag_index()


if __name__ == "__main__":
    app.run(debug=IS_DEV, host="127.0.0.1" if IS_DEV else "0.0.0.0",
            port=int(os.environ.get("PORT", 5000)))
