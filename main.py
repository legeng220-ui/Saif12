#!/usr/bin/env python3
"""Daddy WinGo Telegram board — Ultra Advanced 2027 Edition.

Configure secrets only through environment variables (BOT_TOKEN, OWNER_ID, ...).
All UI is inline-button driven with sub-menus, multi-strategy predictions,
per-user stats, settings, and an advanced owner dashboard.
"""
from __future__ import annotations

import html
import io
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import threading
import time
import unicodedata
import zipfile
from collections import Counter

try:
    import fcntl
except ImportError:  # Windows (local development only)
    fcntl = None
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests
import telebot
from telebot import apihelper, types
from telebot.apihelper import ApiTelegramException
from dotenv import load_dotenv

load_dotenv()
BASE = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("DATABASE_PATH", str(BASE / "data.sqlite3")))
TOKEN = os.getenv("BOT_TOKEN", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
BOT_ID = int(TOKEN.split(":", 1)[0]) if TOKEN.split(":", 1)[0].isdigit() else None
SKIP_DELETE_WEBHOOK = os.getenv("SKIP_DELETE_WEBHOOK", "0").strip().lower() in ("1", "true", "yes", "on")
apihelper.CONNECT_TIMEOUT = max(10, int(os.getenv("TELEGRAM_CONNECT_TIMEOUT", "15")))
apihelper.READ_TIMEOUT = max(60, int(os.getenv("TELEGRAM_READ_TIMEOUT", "75")))

# --- Telegram Bot API endpoint + FILE SIZE LIMITS ---------------------
# Cloud Bot API (api.telegram.org): a bot can download at most 20MB and
# upload at most 50MB per file. More bot tokens do NOT raise this — the
# limit belongs to the Bot API, not to the bot.
# A SELF-HOSTED Bot API server raises both limits to 2000MB:
#   TELEGRAM_API_URL=http://telegram-bot-api:8081     (docker service name)
#   TELEGRAM_API_URL=http://localhost:8081            (same host)
# Then uploading/downloading a 50..2000MB APK works in ONE message.
def _clean_api_base(raw):
    """Normalise TELEGRAM_API_URL and repair the most common mistakes.

    Railway private DNS is a bare hostname, so `foo.railway.internal:8081`
    (no scheme) is extremely common. Without a scheme requests/telebot raise
    `MissingSchema`, which looked like "the server is down".
    """
    raw = (raw or "").strip().strip("'\"").rstrip("/")
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        url = raw
    elif "://" in raw:
        url = raw                      # ftp:// etc. — let the probe complain
    else:
        url = "http://" + raw          # private networking is plain HTTP
    # ".internal" URLs must never be https and never keep a public domain
    if ".railway.internal" in url and url.startswith("https://"):
        url = "http://" + url[len("https://"):]
    return url


def _mb_txt(n):
    """Human size text for a byte count."""
    return f"{n / 1048576:.0f}MB" if n >= 1048576 else f"{max(1, n // 1024)}KB"


BOTAPI_PORT = (os.getenv("TELEGRAM_API_PORT", "8081") or "8081").strip() or "8081"


def _with_port(value):
    """Add the Bot API port when the value is a bare hostname."""
    url = _clean_api_base(value)
    if not url or "://" not in url:
        return url
    parts = urlsplit(url)
    if parts.port:
        return url
    return f"{url}:{BOTAPI_PORT}"


# 1) explicit variable wins (a bare hostname also gets the Bot API port)
API_BASE = _with_port(os.getenv("TELEGRAM_API_URL"))
API_BASE_SOURCE = "TELEGRAM_API_URL" if API_BASE else ""

# 2) otherwise look for a Railway reference variable such as
#    TELEGRAM_BOTAPI_HOST=${{telegram-bot-api.RAILWAY_PRIVATE_DOMAIN}}
if not API_BASE:
    for _name in ("TELEGRAM_BOTAPI_URL", "TELEGRAM_BOTAPI_HOST",
                  "BOTAPI_PRIVATE_DOMAIN", "RAILWAY_BOTAPI_DOMAIN"):
        _val = (os.getenv(_name) or "").strip()
        if _val:
            API_BASE = _with_port(_val)
            if API_BASE:
                API_BASE_SOURCE = f"auto-detected from {_name}"
                break

LOCAL_API = bool(API_BASE)
_CLOUD_API_URL = apihelper.API_URL
_CLOUD_FILE_URL = apihelper.FILE_URL
if LOCAL_API:
    apihelper.API_URL = f"{API_BASE}/bot{{0}}/{{1}}"
    apihelper.FILE_URL = f"{API_BASE}/file/bot{{0}}/{{1}}"


def _redact(text):
    """Never print the bot token, which is part of every Bot API URL."""
    text = str(text)
    if TOKEN and TOKEN in text:
        text = text.replace(TOKEN, "<bot-token>")
    return re.sub(r"/bot\d+:[-\w]+", "/bot<bot-token>", text)


def _mb(name, default):
    try:
        return max(1, int(float(os.getenv(name, str(default))) * 1024 * 1024))
    except Exception:
        return int(default) * 1024 * 1024


# HARD CAPS imposed by the Bot API kind that is actually in use.
# Cloud (api.telegram.org): 20MB download / 50MB upload — no setting can raise
# this. A self-hosted server (TELEGRAM_API_URL) allows up to 2000MB.
CLOUD_MAX_DOWNLOAD = 20 * 1024 * 1024
CLOUD_MAX_UPLOAD = 49 * 1024 * 1024      # 50MB cap, leave 1MB headroom
LOCAL_MAX_DOWNLOAD = 2000 * 1024 * 1024
LOCAL_MAX_UPLOAD = 2000 * 1024 * 1024

_wanted_download = _mb("TELEGRAM_MAX_DOWNLOAD_MB", 2000 if LOCAL_API else 20)
_wanted_upload = _mb("TELEGRAM_MAX_UPLOAD_MB", 2000 if LOCAL_API else 49)

def apply_limits(local):
    """(Re)compute every limit-dependent value for the active endpoint kind."""
    global LOCAL_API, TG_MAX_DOWNLOAD, TG_MAX_UPLOAD, LIMIT_CAPPED
    global LIMIT_TXT, UPLOAD_TXT, LIMIT_MODE, LIMIT_NOTE
    LOCAL_API = bool(local)
    want_down = _mb("TELEGRAM_MAX_DOWNLOAD_MB", 2000 if local else 20)
    want_up = _mb("TELEGRAM_MAX_UPLOAD_MB", 2000 if local else 49)
    if local:
        TG_MAX_DOWNLOAD = min(want_down, LOCAL_MAX_DOWNLOAD)
        TG_MAX_UPLOAD = min(want_up, LOCAL_MAX_UPLOAD)
    else:
        TG_MAX_DOWNLOAD = min(want_down, CLOUD_MAX_DOWNLOAD)
        TG_MAX_UPLOAD = min(want_up, CLOUD_MAX_UPLOAD)
    LIMIT_CAPPED = (not local) and (want_down > CLOUD_MAX_DOWNLOAD
                                    or want_up > CLOUD_MAX_UPLOAD)
    LIMIT_TXT = _mb_txt(TG_MAX_DOWNLOAD)
    UPLOAD_TXT = _mb_txt(TG_MAX_UPLOAD)
    LIMIT_MODE = "LOCAL BOT API SERVER" if local else "CLOUD BOT API"
    if local:
        LIMIT_MODE += f" ({LIMIT_TXT} RECEIVE / {UPLOAD_TXT} SEND)"
    else:
        LIMIT_MODE += f" ({LIMIT_TXT} RECEIVE / {UPLOAD_TXT} SEND)"
    LIMIT_NOTE = ""
    if LIMIT_CAPPED:
        LIMIT_NOTE = (" TELEGRAM_API_URL IS NOT SET, SO THE CLOUD BOT API CAPS EVERY BOT "
                      "AT 20MB RECEIVE / 50MB SEND — TELEGRAM_MAX_*_MB CANNOT RAISE IT.")
    # values defined later in the file; update them too when we re-run at runtime
    return LIMIT_MODE


apply_limits(LOCAL_API)

# --- Telegram blue-menu (/ commands) -----------------------------------
# THE ONLY PLACES TO ADD/REMOVE A COMMAND. Everything the bot can do is a
# button, so the command list stays short and every entry is real code.
BASE_COMMANDS = [
    ("start", "Open the main menu"),
    ("stats", "My win/loss record"),
    ("limits", "File size limit of this bot"),
    ("help", "How to use this bot"),
    ("cancel", "Cancel the current step"),
]

OWNER_COMMANDS = [
    ("admin", "Owner control panel"),
    ("grant", "grant USER_ID - allow channels"),
    ("revoke", "revoke USER_ID - block channels"),
    ("findapi", "Bot API / file limit diagnostics"),
    ("addgate", "Add a join-gate channel"),
    ("removegate", "Remove a join-gate channel"),
    ("boards", "Every board channel + its owner"),
    ("broadcast", "Send a message to all users"),
]


def commands_for(uid=None):
    """BotCommand list for a user; owners get the admin block appended."""
    items = BASE_COMMANDS + (OWNER_COMMANDS if (uid is not None and uid in OWNER_IDS) else [])
    return [types.BotCommand(c, d) for c, d in items]


def register_command_menu():
    """Publish the menu. Safe to call repeatedly; never crashes startup."""
    try:
        bot.set_my_commands(commands_for())
        log.info("Command menu registered (%d public, %d owner-only)",
                 len(BASE_COMMANDS), len(OWNER_COMMANDS))
    except Exception as exc:
        log.warning("set_my_commands failed: %s", _redact(exc))
    for owner in sorted(OWNER_IDS):
        try:
            bot.set_my_commands(commands_for(owner), scope=types.BotCommandScopeChat(owner))
        except Exception as exc:
            log.info("Owner command scope for %s failed: %s", owner, _redact(exc))

OWNER_IDS = {int(x) for x in re.findall(r"\d+", os.getenv("OWNER_ID", ""))}
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata"))
LOGO = BASE / os.getenv("WELCOME_IMAGE", "assets/millionaires_ai_logo.png")
API_URL = os.getenv("WINGO_API_URL", "https://draw.ar-lottery02.com/TrxWinGo/TrxWinGo_1M/GetHistoryIssuePage.json")
FREE_LIMIT = max(1, int(os.getenv("FREE_PREDICTIONS", "6")))
REFERRALS_REQUIRED = max(1, int(os.getenv("REFERRALS_REQUIRED", "2")))
WIN_STICKER_ID = "CAACAgUAAxkBAAEIcaprBXTV9ZnS6p57vQwuP8L-553iWAACOQ4AAlHh6VVjWTLAaFQcZz0E"
CHANNEL_START_STICKER_ID = "CAACAgUAAxkBAAEIcbBrBXVZAQYsMb1sDJ47q1ukPz_IwwACFQ8AAjuEAAFVPAKVzG-_rMU9BA"
SESSION_STOP_STICKER_ID = "CAACAgUAAxkBAAEIcbJrBXVxZHbTsL3_viGYVPm2vDSLQAACTAwAAsCAAAFVTpIwwoGAFb09BA"


if not TOKEN:
    raise SystemExit("BOT_TOKEN is required; set it in Railway Variables (never hardcode it).")

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("millionaires")

PROXY_URL = os.getenv("TELEGRAM_PROXY", "").strip()
if PROXY_URL:
    apihelper.proxy = {"http": PROXY_URL, "https": PROXY_URL}
    log.warning("Telegram API calls go through a proxy: %s",
                re.sub(r"//[^@/]+@", "//***@", PROXY_URL))



# --- minimal health/status web server (Railway needs an open port) -----
def _start_health_server():
    """Serve /health and /limits on $PORT so the container is deployable.

    The bot itself is a polling worker; this tiny server only answers Railway's
    healthcheck (and shows the active file limits for quick verification).
    """
    raw_port = os.getenv("PORT", "").strip()
    if not raw_port.isdigit():
        return None
    port = int(raw_port)

    import json as _json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        server_version = "wingo-bot"

        def do_GET(self):  # noqa: N802
            path = (self.path or "/").split("?")[0]
            if path in ("/", "/health", "/healthz", "/ping"):
                body = _json.dumps({
                    "status": "ok",
                    "mode": LIMIT_MODE,
                    "max_download_mb": TG_MAX_DOWNLOAD // 1048576,
                    "max_upload_mb": TG_MAX_UPLOAD // 1048576,
                    "local_api": LOCAL_API,
                    "api_endpoint": API_BASE or "https://api.telegram.org",
                    "api_source": API_BASE_SOURCE or "default",
                }).encode()
                code = 200
            elif path == "/limits":
                body = (f"MODE: {LIMIT_MODE}\n"
                        f"RECEIVE: {LIMIT_TXT}\nSEND: {UPLOAD_TXT}\n").encode()
                code = 200
            else:
                body, code = b"not found", 404
            self.send_response(code)
            self.send_header("Content-Type", "application/json" if body[:1] == b"{" else "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except Exception:
                pass

        def log_message(self, *a):  # keep the log quiet
            return

    try:
        srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    except Exception as exc:
        log.warning("Health server could not bind :%s (%s)", port, exc)
        return None
    threading.Thread(target=srv.serve_forever, daemon=True, name="health").start()
    log.info("health server on 0.0.0.0:%s (GET /health, /limits)", port)
    return srv


class HandlerExceptionLogger(telebot.ExceptionHandler):
    """Never spam tracebacks for expected Telegram refusals.

    403 "bot can't initiate conversation with a user" simply means that person
    never pressed /start. 400 "file is too big" means the file exceeded the
    endpoint's cap.  Both are normal traffic, not bugs.
    """

    _BENIGN = (
        "bot can't initiate conversation",
        "bot was blocked by the user",
        "user is deactivated",
        "chat not found",
        "file is too big",
        "file too large",
        "message is too long",
        "message to delete not found",
        "message can't be deleted",
        "query is too old",
    )

    def handle(self, exception):
        desc = (getattr(exception, "description", "") or str(exception)).lower()
        if any(m in desc for m in self._BENIGN):
            log.info("Handled Telegram refusal: %s", desc.splitlines()[0][:200])
            return True
        log.error("Unhandled handler error: %s", exception, exc_info=exception)
        return True


bot = telebot.TeleBot(TOKEN, parse_mode="HTML", threaded=True,
                      exception_handler=HandlerExceptionLogger())


def telegram_startup_call(label, callback, attempts=3):
    backoff = 30
    for attempt in range(1, attempts + 1):
        try:
            return callback()
        except ApiTelegramException as exc:
            code = getattr(exc, "error_code", None)
            description = getattr(exc, "description", "") or str(exc)
            if code and 400 <= code < 500 and code != 429:
                raise
            if code == 429:
                match = re.search(r"retry after\s+(\d+)", description, re.IGNORECASE)
                delay = max(1, int(match.group(1)) + 1) if match else backoff
            else:
                delay = backoff
                backoff = min(backoff * 2, 300)
            if attempt >= attempts:
                log.error("Telegram %s failed %s times (%s). Continuing to the polling loop.", label, attempts, description)
                return None
            log.warning("Telegram %s failed (%s); retrying in %s seconds", label, description, delay)
            time.sleep(delay)
        except Exception as exc:
            if attempt >= attempts:
                log.error("Telegram %s network error %s times (%s); continuing to the polling loop.", label, attempts, exc)
                return None
            log.warning("Telegram %s network/startup error (%s); retrying in %s seconds", label, exc, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)
    return None


_lock_handle = None


def acquire_single_instance_lock():
    global _lock_handle
    if fcntl is None:
        return None
    lock_path = DB_PATH.parent / "bot.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _lock_handle = handle
        log.info("Single-instance lock acquired: %s", lock_path)
        return handle
    except BlockingIOError:
        log.error("Another bot process already holds %s. Only ONE instance may poll this bot token.", lock_path)
        raise SystemExit(3)
    except OSError as exc:
        log.warning("Single-instance lock unavailable (%s); continuing anyway", exc)
        return None


def probe_api_endpoint():
    """Check the configured Bot API endpoint (local server or cloud).

    Logs the real file limits and makes it obvious when a self-hosted server
    is unreachable, instead of failing later during an APK upload.
    """
    target = API_BASE or "https://api.telegram.org"
    url = f"{target}/bot{TOKEN}/getMe"
    try:
        resp = requests.get(url, timeout=15)
        code = resp.status_code
        data = {}
        try:
            data = resp.json()
        except Exception:
            pass
        if code == 200 and data.get("ok"):
            user = data.get("result", {})
            log.info("Bot API endpoint OK: %s (bot @%s, id=%s)", target,
                     user.get("username"), user.get("id"))
            log.info("File limits: receive %s / send %s (%s)",
                     LIMIT_TXT, UPLOAD_TXT, LIMIT_MODE)
            if LIMIT_CAPPED:
                log.warning(
                    "Ignored TELEGRAM_MAX_*_MB above the cloud cap: the cloud Bot API "
                    "always enforces 20MB receive / 50MB send. Deploy Dockerfile.botapi "
                    "and set TELEGRAM_API_URL to raise it."
                )
            return True
        log.error("Bot API endpoint %s answered HTTP %s: %s", target, code,
                  _redact(data.get("description") or resp.text[:120]))
        if LOCAL_API:
            log.error(
                "TELEGRAM_API_URL is set but the self-hosted Bot API server is "
                "not answering. Start the telegram-bot-api service (Dockerfile.botapi) "
                "or remove TELEGRAM_API_URL to fall back to the cloud API."
            )
        return False
    except Exception as exc:
        log.error("Bot API endpoint %s unreachable: %s", target, _redact(exc))
        if LOCAL_API:
            log.error(
                "Self-hosted Bot API not reachable at %s — the bot cannot download or "
                "upload files until it is up. Fix the URL (it must be reachable from "
                "this container) or unset TELEGRAM_API_URL to use the cloud API "
                "(20MB receive / 50MB send).", target
            )
        else:
            log.error("Cloud Bot API unreachable — check the network/egress of the host.")
        return False


def use_cloud_api(reason=""):
    """Fall back to api.telegram.org so the bot keeps working."""
    global API_BASE, API_BASE_SOURCE
    if not LOCAL_API and not API_BASE:
        return False
    log.error("Falling back to the cloud Bot API (%s). %s", reason or "", 
              "Files are limited to 20MB receive / 50MB send until the Bot API server is up.")
    API_BASE = ""
    API_BASE_SOURCE = ""
    apihelper.API_URL = _CLOUD_API_URL
    apihelper.FILE_URL = _CLOUD_FILE_URL
    apply_limits(False)
    return True


def _railway_hints():
    """Show every Railway value that can point the bot at the Bot API service."""
    keys = sorted(k for k in os.environ
                  if k.startswith("RAILWAY_") or "BOTAPI" in k.upper()
                  or k in ("TELEGRAM_API_URL", "TELEGRAM_API_PORT"))
    lines = []
    for k in keys:
        if k in ("RAILWAY_TOKEN", "RAILWAY_API_TOKEN"):
            continue
        v = os.environ.get(k, "")
        if k.upper().endswith(("TOKEN", "HASH", "SECRET", "PASSWORD")):
            v = "***"
        lines.append(f"{k}={v}")
    return lines


def _endpoint_safe(endpoint):
    """Never print the bot token that sits inside a self-hosted Bot API URL."""
    return re.sub(r'/bot[^/]*', '/bot<TOKEN>', str(endpoint))


def _endpoint_diag(timeout=6):
    """Human readable status of the Bot API endpoint (for /limits, /health)."""
    if not API_BASE:
        return {
            "endpoint": "https://api.telegram.org (cloud)",
            "source": "default",
            "reachable": True,
            "detail": "cloud API: 20MB receive / 50MB send hard cap",
        }
    url = f"{API_BASE}/bot{TOKEN}/getMe"
    try:
        resp = requests.get(url, timeout=timeout)
        ok = resp.status_code == 200 and (resp.json() or {}).get("ok")
        detail = "self-hosted server answered getMe" if ok else \
                 f"HTTP {resp.status_code}: {resp.text[:120]}"
        return {"endpoint": API_BASE, "source": API_BASE_SOURCE or "TELEGRAM_API_URL",
                "reachable": bool(ok), "detail": _redact(detail)}
    except Exception as exc:
        return {"endpoint": API_BASE, "source": API_BASE_SOURCE or "TELEGRAM_API_URL",
                "reachable": False, "detail": _redact(f"{type(exc).__name__}: {exc}")[:200]}


def startup_identity_check():
    if not probe_api_endpoint():
        if LOCAL_API:
            use_cloud_api("TELEGRAM_API_URL / TELEGRAM_BOTAPI_HOST did not answer")
        return
    try:
        me = bot.get_me()
    except ApiTelegramException as exc:
        code = getattr(exc, "error_code", None)
        if code in (401, 403):
            log.critical("Telegram rejected BOT_TOKEN (%s). Regenerate the token in @BotFather.", exc)
        else:
            log.warning("getMe skipped (%s). token_id=%s", exc, BOT_ID)
        return
    except Exception as exc:
        log.warning("getMe skipped (%s); token_id=%s", exc, BOT_ID)
        return
    log.info("Bot identity: @%s (id=%s) — send /start to this exact bot", me.username, me.id)
    register_command_menu()


# --- small-caps styling (preserved) ---
SMALL = {'a':'ᴀ','b':'ʙ','c':'ᴄ','d':'ᴅ','e':'ᴇ','f':'ꜰ','g':'ɢ','h':'ʜ','i':'ɪ','j':'ᴊ','k':'ᴋ','l':'ʟ','m':'ᴍ','n':'ɴ','o':'ᴏ','p':'ᴘ','q':'ǫ','r':'ʀ','s':'ꜱ','t':'ᴛ','u':'ᴜ','v':'ᴠ','w':'ᴡ','x':'x','y':'ʏ','z':'ᴢ','0':'0','1':'1','2':'2','3':'3','4':'4','5':'5','6':'6','7':'7','8':'8','9':'9','.':'·','-':'−','/':'∕',':':'∶','+':'⁺','=':'⁼','(':'⁽',')':'⁾','!':'ǃ','?':'ʔ'}
SMALL.update({k.upper(): v for k, v in list(SMALL.items()) if k.isalpha()})

_HTML_PART_RE = re.compile(r"(</?(?:b|i)>|&(?:amp|lt|gt|quot|#39|#\d+|#x[0-9a-fA-F]+);)", re.IGNORECASE)

def _sc_plain(value):
    normalized = unicodedata.normalize("NFKD", str(value))
    styled = ''.join(SMALL.get(c, c) for c in normalized)
    # Escape raw text characters that could otherwise be parsed as Telegram HTML.
    return html.escape(styled, quote=False)

def sc(value):
    """Small-cap plain text without corrupting HTML tags/entities; digits stay normal."""
    parts = _HTML_PART_RE.split(str(value))
    return ''.join(part if _HTML_PART_RE.fullmatch(part) else _sc_plain(part) for part in parts if part is not None)

# --- database ---------------------------------------------------------
def conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c

def _table_has_column(c, table, column):
    row = c.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r[1] == column for r in row)

def init_db():
    with conn() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY, first_name TEXT NOT NULL DEFAULT '', username TEXT NOT NULL DEFAULT '',
            referrer INTEGER, free_used INTEGER NOT NULL DEFAULT 0, channel_slots_used INTEGER NOT NULL DEFAULT 0,
            blocked INTEGER NOT NULL DEFAULT 0,
            created TEXT NOT NULL, auto_on INTEGER NOT NULL DEFAULT 0, auto_waiting INTEGER NOT NULL DEFAULT 0,
            schedule TEXT NOT NULL DEFAULT '', last_issue TEXT NOT NULL DEFAULT '', last_trigger TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS channels(
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, chat_id TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1,
            schedule TEXT NOT NULL DEFAULT '', last_trigger TEXT NOT NULL DEFAULT '',
            last_issue TEXT NOT NULL DEFAULT '', auto_on INTEGER NOT NULL DEFAULT 0,
            auto_waiting INTEGER NOT NULL DEFAULT 0, UNIQUE(owner_id,chat_id));
        CREATE TABLE IF NOT EXISTS gates(
            chat_id TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS join_requests(
            user_id INTEGER NOT NULL, chat_id TEXT NOT NULL, requested_at TEXT NOT NULL,
            PRIMARY KEY(user_id,chat_id));
        CREATE TABLE IF NOT EXISTS channel_permissions(
            user_id INTEGER PRIMARY KEY, granted_by INTEGER NOT NULL, granted_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS predictions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, issue TEXT NOT NULL,
            guess TEXT NOT NULL, actual TEXT, confidence INTEGER NOT NULL DEFAULT 0,
            created TEXT NOT NULL, UNIQUE(user_id,issue));
        CREATE TABLE IF NOT EXISTS referrals(
            referrer INTEGER NOT NULL, invitee INTEGER NOT NULL UNIQUE, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS pending_referrals(
            invitee INTEGER PRIMARY KEY, referrer INTEGER NOT NULL, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS prediction_deliveries(
            user_id INTEGER NOT NULL, issue TEXT NOT NULL, chat_id TEXT NOT NULL,
            win_sticker_sent INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id,issue,chat_id));
        ''')
        # ---- 2027 advanced tables ----
        c.executescript('''
        CREATE TABLE IF NOT EXISTS user_settings(
            uid INTEGER PRIMARY KEY, theme TEXT NOT NULL DEFAULT 'classic',
            language TEXT NOT NULL DEFAULT 'en', notifications INTEGER NOT NULL DEFAULT 1,
            strategy TEXT NOT NULL DEFAULT 'ensemble', bankroll INTEGER NOT NULL DEFAULT 1000,
            stake INTEGER NOT NULL DEFAULT 10, updated TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS prediction_stats(
            uid INTEGER PRIMARY KEY, total INTEGER NOT NULL DEFAULT 0, wins INTEGER NOT NULL DEFAULT 0,
            losses INTEGER NOT NULL DEFAULT 0, current_streak INTEGER NOT NULL DEFAULT 0,
            max_streak INTEGER NOT NULL DEFAULT 0, last_result TEXT, updated TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS issue_history(
            issue TEXT PRIMARY KEY, number INTEGER NOT NULL, bs TEXT NOT NULL, recorded_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS user_favorites(
            uid INTEGER NOT NULL, issue TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(uid, issue));
        ''')
        # migrate older schemas
        for table, col, decl in [
            ("users", "last_trigger", "TEXT NOT NULL DEFAULT ''"),
            ("users", "auto_waiting", "INTEGER NOT NULL DEFAULT 0"),
            ("users", "channel_slots_used", "INTEGER NOT NULL DEFAULT 0"),
            ("channels", "schedule", "TEXT NOT NULL DEFAULT ''"),
            ("channels", "last_trigger", "TEXT NOT NULL DEFAULT ''"),
            ("channels", "last_issue", "TEXT NOT NULL DEFAULT ''"),
            ("channels", "auto_on", "INTEGER NOT NULL DEFAULT 0"),
            ("channels", "auto_waiting", "INTEGER NOT NULL DEFAULT 0"),
            ("predictions", "actual", "TEXT"),
            ("predictions", "confidence", "INTEGER NOT NULL DEFAULT 0"),
        ]:
            if not _table_has_column(c, table, col):
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        c.execute('CREATE INDEX IF NOT EXISTS idx_referrals_referrer ON referrals(referrer)')
        # Preserve channel slots already consumed before referral-based unlocking.
        c.execute('''UPDATE users SET channel_slots_used=MAX(channel_slots_used,
                  (SELECT count(*) FROM channels WHERE channels.owner_id=users.id))''')
        # Move legacy user-wide schedules onto each saved channel. Schedules are
        # now managed from the channel list and run only for their selected channel.
        legacy = c.execute("SELECT id,schedule FROM users WHERE schedule<>''").fetchall()
        for user in legacy:
            c.execute("UPDATE channels SET schedule=? WHERE owner_id=? AND active=1 AND schedule=''",
                      (user['schedule'], user['id']))
            c.execute("UPDATE users SET schedule='' WHERE id=?", (user['id'],))
        raw = os.getenv("REQUIRED_CHANNELS", "")
        for part in raw.split(';'):
            bits = [x.strip() for x in part.split('|')]
            if len(bits) == 3 and bits[0] and bits[1] and bits[2].startswith('http'):
                c.execute("INSERT OR IGNORE INTO gates(chat_id,title,url) VALUES(?,?,?)", (bits[0],bits[1],bits[2]))

# --- channel automation permissions ----------------------------------
CHANNEL_FIRST_REFERRALS = 3
CHANNEL_NEXT_REFERRALS = 2

def has_channel_permission(uid, c=None):
    if uid in OWNER_IDS:
        return True
    if c is not None:
        return c.execute('SELECT 1 FROM channel_permissions WHERE user_id=?', (uid,)).fetchone() is not None
    with conn() as db:
        return db.execute('SELECT 1 FROM channel_permissions WHERE user_id=?', (uid,)).fetchone() is not None

def channel_referral_target(uid, c=None):
    if c is not None:
        user = c.execute('SELECT channel_slots_used FROM users WHERE id=?', (uid,)).fetchone()
        count = c.execute('SELECT count(*) FROM referrals WHERE referrer=?', (uid,)).fetchone()[0]
    else:
        with conn() as db:
            user = db.execute('SELECT channel_slots_used FROM users WHERE id=?', (uid,)).fetchone()
            count = db.execute('SELECT count(*) FROM referrals WHERE referrer=?', (uid,)).fetchone()[0]
    used = int(user['channel_slots_used']) if user else 0
    return CHANNEL_FIRST_REFERRALS + CHANNEL_NEXT_REFERRALS * used, count

def channel_referrals_needed(uid):
    if has_channel_permission(uid):
        return 0
    target, count = channel_referral_target(uid)
    return max(0, target - count)

def can_add_channel(uid):
    if has_channel_permission(uid):
        return True
    return channel_referrals_needed(uid) == 0

def can_manage_channels(uid):
    if has_channel_permission(uid) or can_add_channel(uid):
        return True
    with conn() as c:
        return c.execute('SELECT 1 FROM channels WHERE owner_id=? LIMIT 1', (uid,)).fetchone() is not None

def channel_unlock_message(uid):
    if has_channel_permission(uid):
        return 'CHANNEL ACCESS IS UNLOCKED.'
    target, count = channel_referral_target(uid)
    need = max(0, target - count)
    if need:
        purpose = 'YOUR FIRST CHANNEL' if target == CHANNEL_FIRST_REFERRALS else 'THE NEXT CHANNEL'
        return (f'{purpose} IS LOCKED. INVITE {need} MORE VERIFIED REFERRAL'
                f'{"S" if need != 1 else ""} TO UNLOCK IT. VERIFIED REFERRALS: {count}/{target}. '
                f'AFTER THE FIRST CHANNEL, EVERY ADDITIONAL CHANNEL NEEDS 2 MORE VERIFIED REFERRALS.')
    return f'CHANNEL UNLOCKED! YOU HAVE {count} VERIFIED REFERRALS. ADD YOUR NEXT CHANNEL NOW.'

def grant_channel_permission(uid, owner_id):
    with conn() as c:
        c.execute('INSERT OR REPLACE INTO channel_permissions(user_id,granted_by,granted_at) VALUES(?,?,?)',
                  (uid, owner_id, datetime.now(TZ).isoformat()))

def revoke_channel_permission(uid):
    with conn() as c:
        channels = c.execute('SELECT chat_id FROM channels WHERE owner_id=? AND (auto_on=1 OR schedule<>"")', (uid,)).fetchall()
        c.execute('DELETE FROM channel_permissions WHERE user_id=?', (uid,))
        c.execute('''UPDATE users SET channel_slots_used=MAX(channel_slots_used,
                  (SELECT count(*) FROM channels WHERE owner_id=users.id)) WHERE id=?''', (uid,))
        c.execute("UPDATE users SET schedule='' WHERE id=?", (uid,))
        c.execute("UPDATE channels SET schedule='',auto_on=0,auto_waiting=0 WHERE owner_id=?", (uid,))
    for channel in channels:
        send_sticker_safely(channel['chat_id'], SESSION_STOP_STICKER_ID, 'permission revocation stop')

def user_info(uid):
    with conn() as c:
        return c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

def user_settings(uid):
    with conn() as c:
        s = c.execute("SELECT * FROM user_settings WHERE uid=?", (uid,)).fetchone()
        if not s:
            c.execute("INSERT OR IGNORE INTO user_settings(uid,updated) VALUES(?,?)",
                      (uid, datetime.now(TZ).isoformat()))
            c.execute("INSERT OR IGNORE INTO prediction_stats(uid,updated) VALUES(?,?)",
                      (uid, datetime.now(TZ).isoformat()))
            s = c.execute("SELECT * FROM user_settings WHERE uid=?", (uid,)).fetchone()
        return s

def user_stats(uid):
    with conn() as c:
        st = c.execute("SELECT * FROM prediction_stats WHERE uid=?", (uid,)).fetchone()
        if not st:
            c.execute("INSERT OR IGNORE INTO prediction_stats(uid,updated) VALUES(?,?)",
                      (uid, datetime.now(TZ).isoformat()))
            st = c.execute("SELECT * FROM prediction_stats WHERE uid=?", (uid,)).fetchone()
        return st

def upsert_user(u, referrer=None):
    pending_referrer = None
    with conn() as c:
        old = c.execute("SELECT id,referrer FROM users WHERE id=?", (u.id,)).fetchone()
        if not old:
            good_ref = referrer if referrer and referrer != u.id and c.execute("SELECT id FROM users WHERE id=?", (referrer,)).fetchone() else None
            c.execute("INSERT INTO users(id,first_name,username,referrer,created) VALUES(?,?,?,?,?)",
                      (u.id,u.first_name or '',u.username or '',good_ref,datetime.now(TZ).isoformat()))
            if good_ref:
                result = c.execute("INSERT OR IGNORE INTO pending_referrals(invitee,referrer,created) VALUES(?,?,?)",
                                   (u.id,good_ref,datetime.now(TZ).isoformat()))
                if result.rowcount:
                    pending_referrer = good_ref
        else:
            c.execute("UPDATE users SET first_name=?,username=? WHERE id=?", (u.first_name or '',u.username or '',u.id))
            # If the friend had started the bot before opening an invite link,
            # attach the first valid referrer once. Never replace prior attribution.
            good_ref = referrer if referrer and referrer != u.id and c.execute(
                "SELECT id FROM users WHERE id=?", (referrer,)).fetchone() else None
            already_counted = c.execute('SELECT 1 FROM referrals WHERE invitee=?', (u.id,)).fetchone()
            already_pending = c.execute('SELECT 1 FROM pending_referrals WHERE invitee=?', (u.id,)).fetchone()
            if good_ref and old['referrer'] is None and not already_counted and not already_pending:
                c.execute('UPDATE users SET referrer=? WHERE id=? AND referrer IS NULL', (good_ref, u.id))
                result = c.execute("INSERT OR IGNORE INTO pending_referrals(invitee,referrer,created) VALUES(?,?,?)",
                                   (u.id,good_ref,datetime.now(TZ).isoformat()))
                if result.rowcount:
                    pending_referrer = good_ref
    return pending_referrer

def pending_referral(uid):
    with conn() as c:
        return c.execute('SELECT referrer FROM pending_referrals WHERE invitee=?', (uid,)).fetchone()

def complete_pending_referral(uid):
    """Count once the user verifies membership or a received join request at every gate."""
    with conn() as c:
        pending = c.execute('SELECT referrer,created FROM pending_referrals WHERE invitee=?', (uid,)).fetchone()
        if not pending:
            return None
        result = c.execute('INSERT OR IGNORE INTO referrals(referrer,invitee,created) VALUES(?,?,?)',
                           (pending['referrer'],uid,pending['created']))
        c.execute('DELETE FROM pending_referrals WHERE invitee=?', (uid,))
        return pending['referrer'] if result.rowcount else None

def notify_referrer(referrer, invitee):
    u = user_info(invitee)
    invitee_name = (u['first_name'] or u['username'] or 'NEW USER') if u else 'NEW USER'
    total = referral_count(referrer)
    unlocked = ''
    target, _ = channel_referral_target(referrer)
    if not has_channel_permission(referrer):
        if total >= target:
            unlocked = ' YOUR CHANNEL ADD SLOT IS NOW UNLOCKED!'
        else:
            unlocked = f' {channel_referrals_needed(referrer)} MORE VERIFIED REFERRALS UNLOCK YOUR NEXT CHANNEL.'
    message = sc(f'🎉 {invitee_name} joined with your referral link. Your referral is verified and counted. Total referrals: {total}.{unlocked}')
    try:
        bot.send_message(referrer, message)
    except Exception as exc:
        log.info('Could not notify referrer %s: %s', referrer, exc)

def referral_count(uid):
    with conn() as c:
        return c.execute("SELECT count(*) FROM referrals WHERE referrer=?",(uid,)).fetchone()[0]

def pending_referral_count(uid):
    """Invited accounts that started through this link but have not passed the gate check yet."""
    with conn() as c:
        return c.execute("SELECT count(*) FROM pending_referrals WHERE referrer=?", (uid,)).fetchone()[0]

def unlocked_prediction_count(uid):
    return (referral_count(uid) // REFERRALS_REQUIRED) * FREE_LIMIT

def referral_link_caption(uid):
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}" if BOT_USERNAME else ""
    return (f"<b>{sc('YOUR INVITE LINK')}:</b>\n{html.escape(link)}\n\n"
            f"{sc('REFERRALS:')} {referral_count(uid)}\n"
            f"{sc('REFERRALS WAITING FOR VERIFICATION:')} {pending_referral_count(uid)}\n"
            f"{sc('PREDICTIONS UNLOCKED BY REFERRALS:')} {unlocked_prediction_count(uid)}\n"
            f"{sc('NEXT BLOCK NEEDS:')} {referrals_needed(uid)}\n"
            f"{sc('PREDICTIONS LEFT THIS BLOCK:')} {prediction_block_remaining(uid)}\n"
            f"{sc(channel_unlock_message(uid))}")

def referrals_needed(uid):
    """Additional lifetime referrals required for the next prediction block."""
    if uid in OWNER_IDS:
        return 0
    u = user_info(uid)
    if not u or u['free_used'] < FREE_LIMIT:
        return 0
    completed_blocks = int(u['free_used']) // FREE_LIMIT
    required_total = completed_blocks * REFERRALS_REQUIRED
    return max(0, required_total - referral_count(uid))

def prediction_block_remaining(uid):
    if uid in OWNER_IDS:
        return '∞'
    u = user_info(uid)
    if not u:
        return 0
    if not available(uid):
        return 0
    used_in_block = int(u['free_used']) % FREE_LIMIT
    return FREE_LIMIT - used_in_block

def available(uid):
    if uid in OWNER_IDS:
        return True
    u = user_info(uid)
    if not u:
        return False
    if u['free_used'] < FREE_LIMIT:
        return True
    required_total = (int(u['free_used']) // FREE_LIMIT) * REFERRALS_REQUIRED
    return referral_count(uid) >= required_total

def gates():
    with conn() as c:
        return c.execute("SELECT * FROM gates ORDER BY title").fetchall()

_CHAT_ID_CACHE = {}

def has_requested(uid, cid):
    channel_id = str(cid)
    with conn() as c:
        if c.execute("SELECT 1 FROM join_requests WHERE user_id=? AND chat_id=?", (uid, channel_id)).fetchone():
            return True
    # REQUIRED_CHANNELS may use @username while Telegram's join-request update
    # stores the numeric chat ID. Resolve once and compare the canonical ID too.
    if channel_id.startswith('@'):
        canonical = _CHAT_ID_CACHE.get(channel_id.lower())
        if canonical is None:
            try:
                canonical = str(bot.get_chat(channel_id).id)
                _CHAT_ID_CACHE[channel_id.lower()] = canonical
            except Exception as exc:
                log.info('Could not resolve gate username %s for join-request check: %s', channel_id, exc)
        if canonical:
            with conn() as c:
                return c.execute("SELECT 1 FROM join_requests WHERE user_id=? AND chat_id=?",
                                 (uid, canonical)).fetchone() is not None
    return False

def check_gate(uid):
    missing=[]
    for g in gates():
        try:
            m=bot.get_chat_member(g['chat_id'],uid)
            if m.status not in ('member','administrator','creator') and not has_requested(uid,g['chat_id']):
                missing.append(g)
        except Exception as e:
            log.warning("Gate check failed for %s: %s",g['chat_id'],e)
            if not has_requested(uid,g['chat_id']): missing.append(g)
    return missing

# --- owner: board channel overview ------------------------------------
def _channel_kind(title):
    """Classify the stored channel title without any Telegram API call."""
    title = (title or '').strip()
    if title.startswith('@'):
        return 'PUBLIC'
    if 't.me/' in title:
        return 'INVITE LINK'
    return 'PRIVATE'


def _channel_label(r):
    """Name as saved when the channel was added; fall back to the id."""
    title = (r['title'] or '').strip()
    if title.startswith('http'):
        short = title.split('t.me/', 1)[-1].strip('/')
        return '/' + short if short else title
    return title or f'CHANNEL {r["chat_id"]}'


def _channel_owner_line(uid):
    with conn() as c:
        row = c.execute('SELECT first_name,username FROM users WHERE id=?', (uid,)).fetchone()
    if not row:
        return f'ID {uid}'
    name = (row['first_name'] or '').strip() or 'UNKNOWN'
    if row['username']:
        name += f' (@{row["username"]})'
    return f'{html.escape(name)} · ID {uid}'


def board_channels_report():
    """Owner-only: how many channels are on the board, which ones, and whose."""
    with conn() as c:
        rows = c.execute('SELECT owner_id,chat_id,title,active,schedule,auto_on FROM channels ORDER BY owner_id,id').fetchall()
        latest = c.execute('SELECT issue,bs FROM issue_history ORDER BY number DESC LIMIT 1').fetchone()
    total = len(rows)
    active_n = sum(1 for r in rows if r['active'])
    auto_n = sum(1 for r in rows if r['auto_on'])
    owners = sorted({r['owner_id'] for r in rows})

    # every board counts, including empty ones
    boards_with_channels = len(owners)
    with conn() as c:
        all_users = c.execute('SELECT count(*) FROM users').fetchone()[0]
        preds_n = c.execute('SELECT count(*) FROM predictions').fetchone()[0]

    lines = [sc(f'📡 BOARD CHANNELS  (OWNER ONLY)'), '']
    lines.append(sc(f'CHANNELS ON THE BOARD: {total}'))
    lines.append(sc(f'ACTIVE: {active_n}   PAUSED: {total - active_n}   AUTO PREDICTION ON: {auto_n}'))
    lines.append(sc(f'BOARDS (USERS) WITH AT LEAST ONE CHANNEL: {boards_with_channels} / {all_users} USERS'))
    if latest:
        lines.append(sc(f'LATEST ISSUE: {latest["issue"][-5:]}  {latest["bs"] or ""}'))
    else:
        lines.append(sc('LATEST ISSUE: NONE RECORDED YET'))
    lines.append('')

    if not rows:
        lines.append(sc('NO CHANNEL IS ADDED TO ANY BOARD YET.'))
    else:
        for owner_id in owners:
            mine = [r for r in rows if r['owner_id'] == owner_id]
            lines.append(f"<b>👤 {_channel_owner_line(owner_id)}</b>")
            lines.append(sc(f'   CHANNELS: {len(mine)}'))
            for i, r in enumerate(mine, 1):
                if i > 15:
                    lines.append(sc(f'   ... AND {len(mine) - 15} MORE CHANNEL(S) FOR THIS USER.'))
                    break
                state = 'ON' if r['active'] else 'PAUSED'
                extra = []
                if r['auto_on']:
                    extra.append('AUTO')
                if r['schedule']:
                    extra.append('TIMES ' + html.escape(r['schedule']))
                tail = ('  ' + ' · '.join(extra)) if extra else ''
                lines.append(f"   {i}. <b>{html.escape(_channel_label(r))}</b>  [{state}]{tail}")
                lines.append(f"      <code>{html.escape(str(r['chat_id']))}</code> · {sc(_channel_kind(r['title']))}")
            lines.append('')

    lines.append(sc('NAMES COME FROM WHAT WAS SAVED WHEN EACH CHANNEL WAS ADDED — THIS LIST MAKES NO TELEGRAM API CALL AND READS NO POSTS OR MEMBERS.'))
    text = "\n".join(lines)
    if len(text) > 3800:  # stay under Telegram's 4096-character limit
        text = text[:3750].rsplit('\n', 1)[0] + "\n" + sc('… LIST TRUNCATED. USE /boards AFTER REMOVING OLD CHANNELS.')
    return text


# --- advanced keyboard builders ---------------------------------------
def _btn(text, data=None, url=None, style="success"):
    """Build a small-caps, green button for Telegram's current Bot API clients."""
    text = sc(text)
    style = style or "success"
    if url:
        return types.InlineKeyboardButton(text, url=url, style=style)
    return types.InlineKeyboardButton(text, callback_data=data, style=style)

def _grid(kb, btns):
    """Lay buttons out two per row (left + right); an odd leftover goes last."""
    for i in range(0, len(btns), 2):
        kb.row(*btns[i:i + 2])
    return kb

def main_menu_kb(uid):
    btns = [_btn("🎯 PREDICTIONS", "m:pred"),
            _btn("📊 MY STATS", "m:stat"),
            _btn("📢 CHANNELS", "m:chan"),
            _btn("👥 REFERRALS", "m:ref"),
            _btn("⚙️ SETTINGS", "m:set"),
            _btn("❓ HELP", "m:help")]
    if uid in OWNER_IDS:
        # extra button for owners only -> alone on the bottom row
        btns.append(_btn("🔒 OWNER PANEL", "m:own"))
    return _grid(types.InlineKeyboardMarkup(row_width=2), btns)

def predictions_kb():
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(_btn("🎯 WINGO TRX 1 MIN", "a:auto"))
    kb.row(_btn("◀ BACK", "m:main"))
    return kb

def auto_stop_kb(uid):
    kb = types.InlineKeyboardMarkup()
    kb.row(_btn("⏹ STOP AUTO PREDICTION", f"a:stop:{uid}", style="danger"))
    return kb

def channel_stop_kb(uid, chat_id):
    kb = types.InlineKeyboardMarkup()
    kb.row(_btn("⏹ STOP CHANNEL PREDICTION", f"chanstop:{uid}:{chat_id}", style="danger"))
    return kb

def channels_kb(uid):
    """The channel control board intentionally exposes only the four requested actions."""
    kb = types.InlineKeyboardMarkup(row_width=2)
    _grid(kb, [_btn("ADD CHANNEL", "c:add"),
               _btn("REMOVE CHANNEL", "c:rem"),
               _btn("START AUTO PREDICTION", "c:auto"),
               _btn("SET TIME PREDICTION", "c:time")])
    kb.row(_btn("◀ BACK", "m:main"))
    return kb

def referrals_kb(uid):
    kb = types.InlineKeyboardMarkup(row_width=2)
    _grid(kb, [_btn("🔗 MY LINK", "r:link"),
               _btn("🏆 TOP UNLOCKED PREDICTIONS", "r:topunlock")])
    kb.row(_btn("◀ BACK", "m:main"))
    return kb

def settings_text(uid):
    st = user_settings(uid)
    return (f"<b>⚙️ SETTINGS</b>\n\n"
            f"THEME: {html.escape(st['theme'])}\n"
            f"STRATEGY: {html.escape(st['strategy'])}\n"
            f"NOTIFICATIONS: {'ON' if st['notifications'] else 'OFF'}\n"
            f"LANGUAGE: {html.escape(str(st['language'] if 'language' in st.keys() else 'en'))}\n"
            f"BANKROLL: {st['bankroll']}  STAKE: {st['stake']}")


def settings_kb():
    kb = types.InlineKeyboardMarkup(row_width=2)
    _grid(kb, [_btn("🎨 THEME", "s:theme"),
               _btn("🔔 NOTIFICATIONS", "s:notif"),
               _btn("🌐 LANGUAGE", "s:lang"),
               _btn("💰 BANKROLL / STAKE", "s:bank")])
    kb.row(_btn("◀ BACK", "m:main"))
    return kb

def owner_kb():
    kb = types.InlineKeyboardMarkup(row_width=2)
    _grid(kb, [_btn("🚪 GATE CHANNELS", "o:gates"),
               _btn("📢 BROADCAST", "o:bcast"),
               _btn("👥 USERS", "o:users"),
               _btn("📊 SYSTEM STATS", "o:stats"),
               _btn("✅ GRANT ACCESS", "o:grant"),
               _btn("🚫 REVOKE ACCESS", "o:revoke"),
               _btn("📡 BOARD CHANNELS", "o:boards")])
    kb.row(_btn("◀ BACK", "m:main"))
    return kb

def channels_list_kb(uid, rows):
    """Keep legacy channel-list callbacks on the same four-action control board."""
    return channels_kb(uid)

def gates_kb():
    kb = types.InlineKeyboardMarkup(row_width=2)
    _grid(kb, [_btn(f"🚪 {g['title']}", f"delgate:{g['chat_id']}") for g in gates()])
    kb.row(_btn("➕ ADD GATE", "o:addgate"), _btn("◀ BACK", "m:own"))
    return kb

def back_kb(target="m:main"):
    kb = types.InlineKeyboardMarkup(); kb.row(_btn("◀ BACK", target))
    return kb

# --- gate / access helpers --------------------------------------------
def join_markup(missing):
    kb = types.InlineKeyboardMarkup(row_width=2)
    _grid(kb, [types.InlineKeyboardButton(sc("JOIN " + g['title']), url=g['url'], style="success")
               for g in missing])
    kb.row(types.InlineKeyboardButton(sc("I JOINED — CHECK"), callback_data="verify_gate", style="success"))
    return kb

def access_prompt(chat_id, uid):
    missing = check_gate(uid)
    if not missing:
        return False
    try:
        bot.send_message(chat_id, sc("JOIN OR SUBMIT A JOIN REQUEST TO EACH REQUIRED CHANNEL, THEN TAP I JOINED — CHECK. THE BOT VERIFIES MEMBERSHIP OR THAT A REQUEST WAS RECEIVED; IT NEVER APPROVES REQUESTS."),
                         reply_markup=join_markup(missing))
    except ApiTelegramException as exc:
        # 403 = the user blocked the bot / never started it. Nothing to send to;
        # do not let the handler crash.
        log.warning("Access prompt not delivered to %s: %s", uid, exc)
    return True

def gate_ok(uid):
    return not check_gate(uid)

def normalize_chat(raw):
    s = (raw or '').strip()
    if s.startswith('https://t.me/'):
        s = '@' + s.rstrip('/').split('/')[-1]
    if re.fullmatch(r'-100\d{6,}', s):
        return s
    if re.fullmatch(r'@[A-Za-z0-9_]{5,}', s):
        return s
    return None

# --- prediction engine (2027 advanced) --------------------------------
def get_big_small(n):
    return 'BIG' if int(n) >= 5 else 'SMALL'

def stable_prediction(period_number, last_results, prev_prediction=None):
    """The five-rule voting algorithm used by the user's TRX console script."""
    if len(last_results) < 5:
        return random.choice(['BIG', 'SMALL'])
    recent = last_results[-20:]
    last5 = [get_big_small(n) for n in recent[-5:]]
    freq = Counter(last5)
    freq_pred = 'BIG' if freq['BIG'] >= freq['SMALL'] else 'SMALL'
    momentum = sum(1 if last5[i] == last5[i+1] else -1 for i in range(4))
    momentum_pred = 'BIG' if momentum > 0 else 'SMALL'
    cluster_pred = 'BIG' if last5.count('BIG') > last5.count('SMALL') else 'SMALL'
    zigzag = sum(last5[i] != last5[i+1] for i in range(4))
    zigzag_pred = 'SMALL' if zigzag >= 3 else 'BIG'
    dragon = sum(last5[i] == last5[i+1] for i in range(4))
    dragon_pred = 'BIG' if dragon >= 3 else 'SMALL'
    choices = [freq_pred, momentum_pred, cluster_pred, zigzag_pred, dragon_pred]
    pred = Counter(choices).most_common(1)[0][0]
    if random.random() < 0.2:
        pred = 'SMALL' if pred == 'BIG' else 'BIG'
    if prev_prediction and random.random() < 0.05:
        pred = prev_prediction
    return pred

# --- advanced strategies ---------------------------------------------
def _freq_strategy(nums):
    last5 = [get_big_small(n) for n in nums[-5:]]
    c = Counter(last5)
    return 'BIG' if c['BIG'] >= c['SMALL'] else 'SMALL', c['BIG'] + c['SMALL']

def _momentum_strategy(nums):
    last5 = [get_big_small(n) for n in nums[-5:]]
    score = sum(1 if last5[i] == last5[i+1] else -1 for i in range(4))
    return 'BIG' if score > 0 else 'SMALL', abs(score)

def _cluster_strategy(nums):
    last5 = [get_big_small(n) for n in nums[-5:]]
    return 'BIG' if last5.count('BIG') > last5.count('SMALL') else 'SMALL', abs(last5.count('BIG') - last5.count('SMALL'))

def _zigzag_strategy(nums):
    last5 = [get_big_small(n) for n in nums[-5:]]
    zz = sum(last5[i] != last5[i+1] for i in range(4))
    return 'SMALL' if zz >= 3 else 'BIG', zz

def _dragon_strategy(nums):
    last5 = [get_big_small(n) for n in nums[-5:]]
    dr = sum(last5[i] == last5[i+1] for i in range(4))
    return 'BIG' if dr >= 3 else 'SMALL', dr

def _anti_strategy(nums):
    pred, _ = _freq_strategy(nums)
    return ('SMALL' if pred == 'BIG' else 'BIG'), 1

STRATEGIES = {
    'freq': (_freq_strategy, "Frequency"),
    'momentum': (_momentum_strategy, "Momentum"),
    'cluster': (_cluster_strategy, "Cluster"),
    'zigzag': (_zigzag_strategy, "ZigZag"),
    'dragon': (_dragon_strategy, "Dragon"),
    'anti': (_anti_strategy, "Contrarian"),
}

def ensemble_prediction(nums, prev=None, strategy='ensemble'):
    """Run all strategies and vote. Returns (prediction, confidence 0-100, details)."""
    if len(nums) < 5:
        pred = random.choice(['BIG', 'SMALL'])
        return pred, 50, {"note": "insufficient history"}
    votes = Counter()
    details = {}
    for key, (fn, name) in STRATEGIES.items():
        p, conf = fn(nums)
        votes[p] += 1
        details[name] = (p, conf)
    pred, vote_count = votes.most_common(1)[0]
    total = len(STRATEGIES)
    confidence = int(round(100 * vote_count / total))
    # small randomisation to avoid rigidity
    if random.random() < 0.10:
        pred = 'SMALL' if pred == 'BIG' else 'BIG'
        confidence = max(40, confidence - 20)
    if prev and random.random() < 0.05:
        pred = prev
    return pred, confidence, details

def next_issue_number(issue):
    """Increment the full period string without truncating its date/prefix digits."""
    raw = str(issue).strip()
    if raw.isdigit():
        return str(int(raw) + 1).zfill(len(raw))
    match = re.fullmatch(r"(.*?)(\d{1,})", raw)
    if not match:
        raise ValueError(f"Invalid issue number: {raw!r}")
    prefix, suffix = match.groups()
    return prefix + str(int(suffix) + 1).zfill(len(suffix))


def prediction_text(issue, guess, confidence=None):
    """Compact prediction caption without accuracy estimates or disclaimers."""
    conf = f"\n{sc('CONFIDENCE - '+str(confidence)+'%')}" if confidence is not None else ""
    return (f"<b>❗❗❗❗❗ 𝖬𝖨𝖫𝖫𝖨𝖮𝖭𝖠𝖨𝖱𝖤𝖲 ❗❗❗❗❗</b>\n\n"
            f"{sc('PERIOD - '+str(issue))}\n\n"
            f"{sc('PREDICTION - '+guess)}{conf}")

def send_prediction_card(chat_id, text, reply_markup=None):
    """Send the branded AI image first with the prediction as its caption."""
    if LOGO.exists():
        try:
            with LOGO.open('rb') as image:
                return bot.send_photo(chat_id, image, caption=text, parse_mode='HTML', reply_markup=reply_markup)
        except Exception as exc:
            log.warning('Prediction image delivery failed to %s; sending caption as text: %s', chat_id, exc)
    return bot.send_message(chat_id, text, parse_mode='HTML', reply_markup=reply_markup,
                            disable_web_page_preview=True)

def send_sticker_safely(chat_id, sticker_id, purpose, reply_markup=None):
    try:
        bot.send_sticker(chat_id, sticker_id, reply_markup=reply_markup)
        return True
    except Exception as exc:
        log.warning('Could not send %s sticker to %s: %s', purpose, chat_id, exc)
        return False

def send_channel_stop_prompt(uid, chat_id, title):
    """Keep the stop control in the owner's private bot chat, never on channel posts."""
    try:
        bot.send_message(uid,
                         sc(f'CHANNEL PREDICTIONS ARE ACTIVE IN {title}. USE THIS BUTTON TO STOP CHANNEL AUTO PREDICTIONS AND THE SCHEDULE.'),
                         reply_markup=channel_stop_kb(uid, chat_id))
        return True
    except Exception as exc:
        log.warning('Could not send private stop control to channel owner %s: %s', uid, exc)
        return False

def _history_endpoints():
    """Try the configured endpoint and equivalent official mirror hosts."""
    configured = API_URL.strip()
    candidates = []
    if configured:
        for host in ("draw.ar-lottery02.com", "draw.ar-lottery03.com", "draw.ar-lottery01.com"):
            mirror = re.sub(r"draw\.ar-lottery0[123]\.com", host, configured)
            candidates.append(mirror)
        candidates.append(configured)
    return list(dict.fromkeys(candidates))


def _history_rows(payload):
    if isinstance(payload, dict) and isinstance(payload.get("contents"), str):
        try:
            payload = json.loads(payload["contents"])
        except (TypeError, ValueError):
            pass
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = []
        for key in ("data", "result", "records"):
            value = payload.get(key)
            if isinstance(value, dict):
                for list_key in ("list", "records", "items", "history"):
                    if isinstance(value.get(list_key), list):
                        rows = value[list_key]
                        break
            elif isinstance(value, list):
                rows = value
            if rows:
                break
        if not rows:
            for key in ("list", "records", "items", "history"):
                if isinstance(payload.get(key), list):
                    rows = payload[key]
                    break
    else:
        rows = []

    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        issue = next((row.get(k) for k in ("issueNumber", "issue", "Period", "period")
                      if row.get(k) is not None), None)
        number = next((row.get(k) for k in ("number", "num", "Number")
                       if row.get(k) is not None), None)
        if issue is None or number is None:
            continue
        issue = str(issue).strip()
        try:
            number = int(str(number).strip())
        except (TypeError, ValueError):
            continue
        if issue and 0 <= number <= 9:
            result[issue] = {"issue": issue, "number": number}
    def issue_key(item):
        issue = item["issue"]
        try:
            return (1, int(issue))
        except ValueError:
            return (0, issue)
    return sorted(result.values(), key=issue_key, reverse=True)


def fetch_history():
    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 10) AppleWebKit/537.36 Chrome/139.0.0.0 Mobile Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://hgnice.biz",
        "Referer": "https://hgnice.biz/",
    }
    errors = []
    for endpoint in _history_endpoints():
        try:
            response = requests.get(endpoint, params={"ts": int(time.time() * 1000)},
                                    headers=headers, timeout=(5, 10))
            response.raise_for_status()
            items = _history_rows(response.json())
            if items:
                return items
            errors.append(f"{endpoint}: no valid issue/number rows")
        except Exception as exc:
            errors.append(f"{endpoint}: {exc}")
    summary = " | ".join(errors[-3:])
    log.warning("All lottery history endpoints failed: %s", summary)
    raise RuntimeError("All lottery history endpoints failed: " + summary)

def cache_history(history):
    with conn() as c:
        now = datetime.now(TZ).isoformat()
        for x in history:
            c.execute("INSERT OR REPLACE INTO issue_history(issue,number,bs,recorded_at) VALUES(?,?,?,?)",
                      (x['issue'], x['number'], get_big_small(x['number']), now))

def settle_results(history):
    by_issue = {x['issue']: get_big_small(x['number']) for x in history}
    cache_history(history)
    now = datetime.now(TZ).isoformat()
    with conn() as c:
        rows = c.execute("SELECT id,user_id,issue,guess FROM predictions WHERE actual IS NULL").fetchall()
        for row in rows:
            actual = by_issue.get(row['issue'])
            if not actual:
                continue
            c.execute("UPDATE predictions SET actual=? WHERE id=?", (actual, row['id']))
            won = (row['guess'] == actual)
            st = c.execute("SELECT * FROM prediction_stats WHERE uid=?", (row['user_id'],)).fetchone()
            if not st:
                c.execute("INSERT INTO prediction_stats(uid,total,wins,losses,current_streak,max_streak,last_result,updated) VALUES(?,0,0,0,0,0,?,?)",
                          (row['user_id'], now, now))
                st = c.execute("SELECT * FROM prediction_stats WHERE uid=?", (row['user_id'],)).fetchone()
            total = st['total'] + 1
            wins = st['wins'] + (1 if won else 0)
            losses = st['losses'] + (0 if won else 1)
            streak = st['current_streak']
            if won:
                streak = streak + 1 if streak >= 0 else 1
            else:
                streak = streak - 1 if streak <= 0 else -1
            max_streak = max(st['max_streak'], abs(streak))
            c.execute("UPDATE prediction_stats SET total=?,wins=?,losses=?,current_streak=?,max_streak=?,last_result=?,updated=? WHERE uid=?",
                      (total, wins, losses, streak, max_streak, 'W' if won else 'L', now, row['user_id']))
            # bankroll update (simple flat stake)
            us = c.execute("SELECT stake FROM user_settings WHERE uid=?", (row['user_id'],)).fetchone()
            stake = us['stake'] if us else 10
            c.execute("UPDATE user_settings SET bankroll = bankroll + ? WHERE uid=?", (stake if won else -stake, row['user_id']))
    # Send the configured win sticker once to every chat that actually received
    # that prediction. Failed Telegram sends remain pending for a later retry.
    with conn() as c:
        deliveries = c.execute(
            "SELECT d.user_id,d.issue,d.chat_id FROM prediction_deliveries d "
            "JOIN predictions p ON p.user_id=d.user_id AND p.issue=d.issue "
            "WHERE p.actual=p.guess AND d.win_sticker_sent=0"
        ).fetchall()
    for delivery in deliveries:
        if send_sticker_safely(delivery['chat_id'], WIN_STICKER_ID, 'prediction win'):
            with conn() as c:
                c.execute("UPDATE prediction_deliveries SET win_sticker_sent=1 WHERE user_id=? AND issue=? AND chat_id=?",
                          (delivery['user_id'], delivery['issue'], delivery['chat_id']))

def referral_markup(uid):
    if not BOT_USERNAME:
        return None
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(types.InlineKeyboardButton(sc("SHARE INVITE LINK"), url=f"https://t.me/share/url?url={link}", style="success"),
           types.InlineKeyboardButton(sc("COPY LINK"), callback_data=f"copylink:{uid}", style="success"))
    return kb

def channels_text(uid):
    with conn() as c:
        rows = c.execute("SELECT chat_id,title,active,schedule FROM channels WHERE owner_id=? ORDER BY id", (uid,)).fetchall()
    if not rows:
        return sc("NO CHANNELS SAVED. TAP ADD CHANNEL.")
    return "\n".join(f"• {html.escape(r['title'] or r['chat_id'])} ({'ON' if r['active'] else 'OFF'}) — {html.escape(r['chat_id'])} | TIMES: {html.escape(r['schedule'] or 'NOT SET')}" for r in rows)

def parse_schedule_times(text):
    """Return canonical channel-local daily times, empty string for clear/skip, None if invalid."""
    raw = (text or '').strip().upper()
    if raw in ('CLEAR', 'OFF', 'NONE', 'SKIP'):
        return ''
    vals = []
    for item in re.split(r'[,;\s]+', text.strip()):
        if not item:
            continue
        if not re.fullmatch(r'\d{1,2}:\d{2}', item):
            return None
        hour, minute = map(int, item.split(':'))
        if hour > 23 or minute > 59:
            return None
        vals.append(f'{hour:02d}:{minute:02d}')
    return ','.join(sorted(set(vals))) if vals and len(set(vals)) <= 10 else None

# --- per-user pending prompts -----------------------------------------
pending = {}
pending_lock = threading.Lock()

def set_pending(uid, mode):
    with pending_lock:
        pending[uid] = mode

def get_pending(uid):
    with pending_lock:
        return pending.get(uid)

def clear_pending(uid):
    with pending_lock:
        pending.pop(uid, None)

# --- message handlers -------------------------------------------------
@bot.message_handler(commands=['start'])
def start(m):
    log.info("/start received from user %s in chat %s", m.from_user.id, m.chat.id)
    arg = m.text.split(maxsplit=1)[1] if len(m.text.split()) > 1 else ''
    ref = int(arg[4:]) if arg.startswith('ref_') and arg[4:].isdigit() else None
    upsert_user(m.from_user, ref)
    user_settings(m.from_user.id)  # ensure settings row exists
    user_stats(m.from_user.id)     # ensure stats row exists
    if access_prompt(m.chat.id, m.from_user.id):
        return
    if pending_referral(m.from_user.id):
        bot.send_message(m.chat.id,
                         sc('YOUR CHANNEL MEMBERSHIP OR JOIN REQUEST IS DETECTED. TAP I JOINED — CHECK TO VERIFY YOUR REFERRAL. THE BOT ONLY CHECKS THE REQUEST; IT DOES NOT APPROVE IT.'),
                         reply_markup=join_markup([]))
        return
    welcome(m.chat.id, m.from_user)

@bot.message_handler(commands=['help'])
def help_cmd(m):
    upsert_user(m.from_user)
    uid = m.from_user.id
    lines = [
        "<b>❓ HELP — WHAT EACH BUTTON DOES</b>",
        "",
        "🎯 <b>PREDICTIONS</b> — " + sc("start private auto predictions; they keep coming until you press STOP"),
        "📊 <b>MY STATS</b> — " + sc("your win/loss record and streak"),
        "📢 <b>CHANNELS</b> — " + sc("add / remove a channel, start channel auto prediction, set its daily time"),
        "👥 <b>REFERRALS</b> — " + sc("your invite link and the top unlocked predictions"),
        "⚙️ <b>SETTINGS</b> — " + sc("theme, notifications, language, bankroll and stake"),
    ]
    if uid in OWNER_IDS:
        lines += ["", "<b>OWNER COMMANDS</b>",
                  html.escape("/admin /grant /revoke /findapi "
                              "/addgate /removegate /broadcast"),
                  sc("THE OWNER PANEL ALSO HAS GRANT / REVOKE FOR CHANNEL ACCESS.")]
    lines += ["", "" + sc("COMMANDS: /start /stats /limits /help /cancel")]
    bot.send_message(m.chat.id, "\n".join(lines), parse_mode='HTML',
                     reply_markup=main_menu_kb(uid))

@bot.callback_query_handler(func=lambda q: q.data == 'verify_gate')
def verify_gate(q):
    try:
        uid = q.from_user.id
        missing = check_gate(uid)
        if missing:
            bot.answer_callback_query(q.id, sc("NOT VERIFIED YET. JOIN OR SUBMIT REQUESTS FIRST."), show_alert=True)
            bot.edit_message_reply_markup(q.message.chat.id, q.message.message_id, reply_markup=join_markup(missing))
            return
        if pending_referral(uid):
            # check_gate above accepts either confirmed membership or a recorded
            # join request. Do not require approval: we only verify the request exists.
            referrer = complete_pending_referral(uid)
            if referrer:
                notify_referrer(referrer, uid)
        bot.answer_callback_query(q.id, sc("ACCESS VERIFIED ✅"), show_alert=True)
        welcome(q.message.chat.id, q.from_user)
    except Exception as e:
        log.exception("gate verification error %s", e)
        bot.answer_callback_query(q.id, sc("CHECK FAILED. TRY AGAIN."), show_alert=True)

def edit_callback_message(q, text, *args, **kwargs):
    """Edit text or photo caption as appropriate, falling back to a new message."""
    chat_id = q.message.chat.id
    message_id = q.message.message_id
    edit_kwargs = dict(kwargs)
    edit_kwargs.pop('disable_web_page_preview', None)  # caption edits do not accept this option
    try:
        is_media = getattr(q.message, 'content_type', None) != 'text'
        if is_media:
            if getattr(q.message, 'caption', None) is None:
                raise ValueError('Media message has no caption to edit')
            return bot.edit_message_caption(chat_id=chat_id, message_id=message_id,
                                            caption=text, **edit_kwargs)
        return bot.edit_message_text(text, chat_id, message_id, **kwargs)
    except Exception as exc:
        log.info('Callback message edit failed; sending replacement: %s', exc)
        send_kwargs = dict(kwargs)
        send_kwargs.pop('disable_web_page_preview', None)
        return bot.send_message(chat_id, text, **send_kwargs)

# --- advanced callback router -----------------------------------------
def _callback_router(q):
    uid = q.from_user.id
    data = q.data or ""
    upsert_user(q.from_user)

    if data.startswith('favadd:'):
        issue = data.split(':', 1)[1]
        with conn() as c:
            c.execute('INSERT OR REPLACE INTO user_favorites(uid,issue,note) VALUES(?,?,?)', (uid, issue, ''))
        bot.answer_callback_query(q.id, sc(f'FAVORITE SAVED: #{issue[-5:]}'))
        return

    if data in ('admin_addgate', 'admin_broadcast', 'admin_showgates'):
        if uid not in OWNER_IDS:
            bot.answer_callback_query(q.id, sc('OWNER ONLY.'), show_alert=True); return
        if data == 'admin_addgate':
            set_pending(uid, 'add_gate')
            bot.answer_callback_query(q.id)
            bot.send_message(uid, sc('SEND: CHANNEL_ID | DISPLAY NAME | INVITE URL. BOT MUST BE ADMIN.'))
        elif data == 'admin_broadcast':
            set_pending(uid, 'broadcast')
            bot.answer_callback_query(q.id)
            bot.send_message(uid, sc('SEND THE BROADCAST MESSAGE NOW.'))
        else:
            bot.answer_callback_query(q.id)
            bot.send_message(uid, sc('GATE CHANNELS\n' + ('\n'.join(f"{g['title']} — {g['chat_id']}" for g in gates()) or 'NO GATE CHANNELS CONFIGURED')))
        return

    # ---- navigation ----
    if data == 'm:main':
        if access_prompt(q.message.chat.id, uid):
            bot.answer_callback_query(q.id); return
        bot.answer_callback_query(q.id)
        edit_callback_message(q, sc("🏠 <b>MAIN MENU</b>\nChoose an option below."),
                              q.message.chat.id, q.message.message_id, reply_markup=main_menu_kb(uid))
        return
    if data == 'm:pred':
        if access_prompt(q.message.chat.id, uid):
            bot.answer_callback_query(q.id); return
        bot.answer_callback_query(q.id)
        edit_callback_message(q, sc("🎯 <b>PREDICTIONS</b>\nPick a prediction mode."),
                              q.message.chat.id, q.message.message_id, reply_markup=predictions_kb())
        return
    if data == 'm:stat':
        if access_prompt(q.message.chat.id, uid):
            bot.answer_callback_query(q.id); return
        st = user_stats(uid)
        winrate = round(100 * st['wins'] / st['total'], 1) if st['total'] else 0.0
        text = (f"<b>📊 MY STATS</b>\n\n"
                f"TOTAL: {st['total']}  WINS: {st['wins']}  LOSSES: {st['losses']}\n"
                f"WIN RATE: {winrate}%\n"
                f"CURRENT STREAK: {st['current_streak']}  MAX STREAK: {st['max_streak']}\n"
                f"LAST RESULT: {st['last_result'] or 'N/A'}")
        bot.answer_callback_query(q.id)
        edit_callback_message(q, text, q.message.chat.id, q.message.message_id,
                              reply_markup=back_kb('m:main'), parse_mode='HTML')
        return
    if data == 'm:chan':
        if access_prompt(q.message.chat.id, uid):
            bot.answer_callback_query(q.id); return
        bot.answer_callback_query(q.id)
        with conn() as c:
            mine_n = c.execute('SELECT count(*) FROM channels WHERE owner_id=?', (uid,)).fetchone()[0]
            mine_on = c.execute('SELECT count(*) FROM channels WHERE owner_id=? AND active=1', (uid,)).fetchone()[0]
        bot.send_message(uid, sc(f"📢 <b>CHANNELS</b>\nManage your prediction destinations.\n\nYOUR CHANNELS: {mine_n}  (ACTIVE: {mine_on})\nType /start to return to the main menu."),
                         reply_markup=channels_kb(uid))
        return
    if data == 'm:ref':
        if access_prompt(q.message.chat.id, uid):
            bot.answer_callback_query(q.id); return
        bot.answer_callback_query(q.id)
        edit_callback_message(q, sc("👥 <b>REFERRALS</b>\nInvite friends to unlock more predictions."),
                              q.message.chat.id, q.message.message_id, reply_markup=referrals_kb(uid))
        return
    if data == 'm:set':
        if access_prompt(q.message.chat.id, uid):
            bot.answer_callback_query(q.id); return
        text = settings_text(uid)
        bot.answer_callback_query(q.id)
        edit_callback_message(q, text, q.message.chat.id, q.message.message_id,
                              reply_markup=settings_kb(), parse_mode='HTML')
        return
    if data == 'm:help':
        bot.answer_callback_query(q.id)
        edit_callback_message(q, sc("❓ <b>HELP</b>\n• CHANNELS — unlock your first channel with 3 verified referrals; each next channel needs 2 more\n• REFERRALS — invite friends to unlock channels and prediction blocks\n• STATS — track your win/loss record\n• SETTINGS — theme, strategy, bankroll\nOWNER — gate channels, broadcast, stats"),
                              q.message.chat.id, q.message.message_id,
                              reply_markup=back_kb('m:main'), parse_mode='HTML')
        return
    if data == 'm:own':
        if uid not in OWNER_IDS:
            bot.answer_callback_query(q.id, sc('OWNER ONLY.'), show_alert=True); return
        bot.answer_callback_query(q.id)
        with conn() as c:
            users = c.execute('SELECT count(*) FROM users').fetchone()[0]
            req = c.execute('SELECT count(*) FROM join_requests').fetchone()[0]
        with conn() as c:
            chan_total = c.execute('SELECT count(*) FROM channels').fetchone()[0]
            chan_owners = c.execute('SELECT count(DISTINCT owner_id) FROM channels').fetchone()[0]
        text = (f"<b>🔒 OWNER PANEL</b>\n\n"
                f"USERS: {users}\nRECORDED JOIN REQUESTS: {req}\nGATE CHANNELS: {len(gates())}\n"
                f"BOARD CHANNELS: {chan_total} (OWNED BY {chan_owners} USER{'S' if chan_owners != 1 else ''})")
        edit_callback_message(q, text, q.message.chat.id, q.message.message_id,
                              reply_markup=owner_kb(), parse_mode='HTML')
        return

    # ---- predictions actions ----
    if data in ('a:auto', 'a:manual'):
        if access_prompt(q.message.chat.id, uid):
            bot.answer_callback_query(q.id); return
        u = user_info(uid)
        if u and u['auto_on']:
            bot.answer_callback_query(q.id, sc('AUTO PREDICTION IS ALREADY RUNNING. USE THE STOP BUTTON UNDER A PREDICTION.'), show_alert=True)
            return
        if not available(uid):
            needed = referrals_needed(uid)
            bot.answer_callback_query(q.id,
                                      sc(f'INVITE {needed} MORE REFERRALS TO UNLOCK THE NEXT {FREE_LIMIT}-PREDICTION BLOCK.'),
                                      show_alert=True)
            return
        with conn() as c:
            c.execute('UPDATE users SET auto_on=1,auto_waiting=0 WHERE id=?', (uid,))
        bot.answer_callback_query(q.id, sc('AUTOMATIC PREDICTIONS STARTED.'))
        bot.send_message(uid,
                         sc('WINGO TRX 1 MIN AUTO PREDICTION IS RUNNING. NEW PERIODS WILL ARRIVE AUTOMATICALLY. TAP STOP BELOW ANY PREDICTION TO END THE SESSION.'),
                         reply_markup=auto_stop_kb(uid))
        return
    if data.startswith('a:stop'):
        parts = data.split(':')
        target_uid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else uid
        if target_uid != uid:
            bot.answer_callback_query(q.id, sc('THIS STOP BUTTON BELONGS TO ANOTHER USER.'), show_alert=True); return
        with conn() as c:
            c.execute('UPDATE users SET auto_on=0,auto_waiting=0 WHERE id=?', (uid,))
        bot.answer_callback_query(q.id, sc('AUTO PREDICTION STOPPED.'))
        try:
            bot.edit_message_reply_markup(q.message.chat.id, q.message.message_id, reply_markup=None)
        except Exception:
            pass
        bot.send_message(uid, sc('AUTO PREDICTION STOPPED.'), reply_markup=main_menu_kb(uid))
        return
    if data.startswith('chanstop:'):
        parts = data.split(':', 2)
        if len(parts) != 3 or not parts[1].isdigit() or int(parts[1]) != uid:
            bot.answer_callback_query(q.id, sc('THIS STOP BUTTON BELONGS TO ANOTHER USER.'), show_alert=True); return
        cid = parts[2]
        if str(q.message.chat.id) != str(uid):
            bot.answer_callback_query(q.id, sc('USE THE STOP BUTTON IN YOUR PRIVATE BOT CHAT.'), show_alert=True); return
        if not can_manage_channels(uid):
            bot.answer_callback_query(q.id, sc('ONLY THE CHANNEL OWNER CAN STOP THIS SESSION.'), show_alert=True); return
        with conn() as c:
            row = c.execute('SELECT auto_on,schedule FROM channels WHERE owner_id=? AND chat_id=?', (uid, cid)).fetchone()
            if row:
                c.execute("UPDATE channels SET auto_on=0,auto_waiting=0,schedule='',last_trigger='' WHERE owner_id=? AND chat_id=?",
                          (uid, cid))
        if not row:
            bot.answer_callback_query(q.id, sc('CHANNEL NOT FOUND.'), show_alert=True); return
        if row['auto_on'] or row['schedule']:
            send_sticker_safely(cid, SESSION_STOP_STICKER_ID, 'channel session stop')
        bot.answer_callback_query(q.id, sc('CHANNEL PREDICTION STOPPED.'))
        try:
            bot.edit_message_reply_markup(q.message.chat.id, q.message.message_id, reply_markup=None)
        except Exception:
            pass
        bot.send_message(uid, sc('CHANNEL AUTO PREDICTION AND SCHEDULE STOPPED.'), reply_markup=channels_kb(uid))
        return
    if data.startswith('schedstop:'):
        parts = data.split(':', 2)
        if len(parts) != 3 or not parts[1].isdigit() or int(parts[1]) != uid:
            bot.answer_callback_query(q.id, sc('THIS SCHEDULE BUTTON BELONGS TO ANOTHER USER.'), show_alert=True); return
        cid = parts[2]
        with conn() as c:
            row = c.execute("SELECT schedule,auto_on FROM channels WHERE owner_id=? AND chat_id=?", (uid, cid)).fetchone()
            c.execute("UPDATE channels SET schedule='',last_trigger='' WHERE owner_id=? AND chat_id=?", (uid, cid))
        if row and row['schedule'] and not row['auto_on']:
            send_sticker_safely(cid, SESSION_STOP_STICKER_ID, 'scheduled session stop')
        bot.answer_callback_query(q.id, sc('THIS CHANNEL SCHEDULE HAS BEEN STOPPED.'))
        try:
            bot.edit_message_reply_markup(q.message.chat.id, q.message.message_id, reply_markup=None)
        except Exception:
            pass
        bot.send_message(uid, sc('THIS CHANNEL’S SCHEDULE HAS BEEN STOPPED.'), reply_markup=main_menu_kb(uid))
        return
    if data == 'a:settime':
        bot.answer_callback_query(q.id)
        bot.send_message(uid, sc('OPEN CHANNELS, TAP MY CHANNELS, THEN TAP THAT CHANNEL’S SCHEDULE BUTTON TO SET OR CHANGE TIMES.'),
                         reply_markup=main_menu_kb(uid))
        return
    if data == 'a:multi':
        st = user_settings(uid)
        txt = (f"<b>🔮 MULTI-STRATEGY</b>\n\nCurrent strategy: {html.escape(st['strategy'])}\n\n"
               f"Available: ensemble, freq, momentum, cluster, zigzag, dragon, anti\n"
               f"Use /strategy <name> to switch.")
        bot.answer_callback_query(q.id)
        edit_callback_message(q, txt, q.message.chat.id, q.message.message_id, reply_markup=back_kb('m:pred'), parse_mode='HTML')
        return
    if data == 'a:fav':
        with conn() as c:
            rows = c.execute("SELECT issue,note FROM user_favorites WHERE uid=? ORDER BY issue DESC LIMIT 10", (uid,)).fetchall()
        body = "\n".join(f"#{r['issue'][-5:]} {html.escape(r['note'] or '')}" for r in rows) or sc('NO FAVORITES.')
        bot.answer_callback_query(q.id)
        edit_callback_message(q, f"<b>💾 FAVORITES</b>\n\n{body}", q.message.chat.id, q.message.message_id,
                              reply_markup=back_kb('m:pred'), parse_mode='HTML')
        return

    # ---- channels actions ----
    if data == 'c:list':
        if access_prompt(q.message.chat.id, uid):
            bot.answer_callback_query(q.id); return
        with conn() as c:
            rows = c.execute("SELECT chat_id,title,active,schedule FROM channels WHERE owner_id=? ORDER BY id", (uid,)).fetchall()
        bot.answer_callback_query(q.id)
        if not rows:
            edit_callback_message(q, sc('NO CHANNELS SAVED.'), q.message.chat.id, q.message.message_id,
                                  reply_markup=channels_kb(uid))
        else:
            edit_callback_message(q, sc('📋 YOUR CHANNELS'), q.message.chat.id, q.message.message_id,
                                  reply_markup=channels_list_kb(uid, rows))
        return
    if data.startswith('setchan:'):
        if not can_manage_channels(uid):
            bot.answer_callback_query(q.id, sc('OWNER PERMISSION REQUIRED.'), show_alert=True); return
        cid = data.split(':', 1)[1]
        with conn() as c:
            channel = c.execute('SELECT title,schedule FROM channels WHERE owner_id=? AND chat_id=?', (uid, cid)).fetchone()
        if not channel:
            bot.answer_callback_query(q.id, sc('CHANNEL NOT FOUND.'), show_alert=True); return
        set_pending(uid, f'set_channel_time:{cid}')
        bot.answer_callback_query(q.id)
        bot.send_message(uid, sc(f'SCHEDULE FOR {html.escape(channel["title"] or cid)}. SEND 24-HOUR TIMES, E.G. 09:30, 18:45. TYPE CLEAR TO REMOVE OR SKIP TO LEAVE UNSET. TIMEZONE: {TZ}'),
                         reply_markup=main_menu_kb(uid))
        return
    if data.startswith('toggchan:'):
        cid = data.split(':', 1)[1]
        with conn() as c:
            row = c.execute('SELECT active FROM channels WHERE owner_id=? AND chat_id=?', (uid, cid)).fetchone()
            if not row:
                bot.answer_callback_query(q.id, sc('CHANNEL NOT FOUND.'), show_alert=True); return
            new = 0 if row['active'] else 1
            c.execute('UPDATE channels SET active=? WHERE owner_id=? AND chat_id=?', (new, uid, cid))
        bot.answer_callback_query(q.id, sc(('CHANNEL ENABLED.' if new else 'CHANNEL DISABLED.')))
        with conn() as c:
            rows = c.execute("SELECT chat_id,title,active,schedule FROM channels WHERE owner_id=? ORDER BY id", (uid,)).fetchall()
        bot.edit_message_reply_markup(q.message.chat.id, q.message.message_id, reply_markup=channels_list_kb(uid, rows))
        return
    if data.startswith('delchan:'):
        cid = data.split(':', 1)[1]
        with conn() as c:
            c.execute('DELETE FROM channels WHERE owner_id=? AND chat_id=?', (uid, cid))
        bot.answer_callback_query(q.id, sc('CHANNEL REMOVED.'))
        with conn() as c:
            rows = c.execute("SELECT chat_id,title,active,schedule FROM channels WHERE owner_id=? ORDER BY id", (uid,)).fetchall()
        bot.edit_message_reply_markup(q.message.chat.id, q.message.message_id, reply_markup=channels_list_kb(uid, rows))
        return
    if data == 'c:add':
        if not can_add_channel(uid):
            bot.answer_callback_query(q.id, sc('CHANNEL ADD LOCKED. SEE YOUR REFERRAL PAGE FOR THE VERIFIED REFERRAL TARGET.'), show_alert=True)
            bot.send_message(uid, sc(channel_unlock_message(uid)), reply_markup=referral_markup(uid))
            return
        set_pending(uid, 'add_channel')
        bot.answer_callback_query(q.id)
        bot.send_message(uid, sc('SEND YOUR CHANNEL @USERNAME OR -100 CHANNEL ID. ADD THE BOT AS ADMIN FIRST. TYPE /cancel TO CANCEL.'),
                         reply_markup=channels_kb(uid))
        return
    if data == 'c:rem':
        if not can_manage_channels(uid):
            bot.answer_callback_query(q.id, sc('OWNER PERMISSION REQUIRED.'), show_alert=True); return
        set_pending(uid, 'remove_channel')
        bot.answer_callback_query(q.id)
        bot.send_message(uid, sc('SEND THE CHANNEL @USERNAME OR -100 ID TO REMOVE FROM YOUR BOARD. TYPE /cancel TO CANCEL.'),
                         reply_markup=channels_kb(uid))
        return
    if data == 'c:auto':
        if not can_manage_channels(uid):
            bot.answer_callback_query(q.id, sc('OWNER PERMISSION REQUIRED.'), show_alert=True); return
        with conn() as c:
            channels = c.execute('SELECT chat_id,title,auto_on FROM channels WHERE owner_id=? AND active=1 ORDER BY id', (uid,)).fetchall()
        if not channels:
            bot.answer_callback_query(q.id, sc('ADD A CHANNEL FIRST.'), show_alert=True); return
        set_pending(uid, 'channel_auto')
        bot.answer_callback_query(q.id)
        bot.send_message(uid, sc('SEND THE CHANNEL @USERNAME OR -100 ID TO START OR STOP AUTO PREDICTION. TYPE /cancel TO CANCEL.'),
                         reply_markup=channels_kb(uid))
        return
    if data == 'c:time':
        if not can_manage_channels(uid):
            bot.answer_callback_query(q.id, sc('OWNER PERMISSION REQUIRED.'), show_alert=True); return
        set_pending(uid, 'channel_time_target')
        bot.answer_callback_query(q.id)
        bot.send_message(uid, sc('SEND THE CHANNEL @USERNAME OR -100 ID TO SET ITS DAILY PREDICTION TIME. TYPE /cancel TO CANCEL.'),
                         reply_markup=channels_kb(uid))
        return

    # ---- referrals actions ----
    if data == 'r:link':
        if not BOT_USERNAME:
            bot.answer_callback_query(q.id, sc('REFERRAL LINK NOT CONFIGURED.'), show_alert=True); return
        bot.answer_callback_query(q.id)
        edit_callback_message(q, referral_link_caption(uid),
                              q.message.chat.id, q.message.message_id,
                              reply_markup=referral_markup(uid), disable_web_page_preview=True, parse_mode='HTML')
        return
    if data in ('r:top', 'r:topunlock'):
        with conn() as c:
            rows = c.execute(
                'SELECT u.id,u.first_name,count(r.invitee) AS referrals '
                'FROM users u JOIN referrals r ON r.referrer=u.id '
                'GROUP BY u.id ORDER BY u.id'
            ).fetchall()
        ranked = sorted(((row['first_name'] or 'USER',
                          (row['referrals'] // REFERRALS_REQUIRED) * FREE_LIMIT,
                          row['referrals']) for row in rows), key=lambda item: (-item[1], -item[2], item[0].casefold()))
        body = '\n'.join(f"{i}. {sc(name)} — {unlocked} {sc('PREDICTIONS UNLOCKED')}" for i, (name, unlocked, _refs) in enumerate(ranked[:10], 1) if unlocked > 0)
        body = body or sc('NO PREDICTION BLOCKS UNLOCKED YET.')
        bot.answer_callback_query(q.id)
        edit_callback_message(q, '<b>🏆 ' + sc('TOP UNLOCKED PREDICTIONS') + '</b>\n\n' + body,
                              q.message.chat.id, q.message.message_id, reply_markup=back_kb('m:ref'), parse_mode='HTML')
        return
    if data.startswith('copylink:'):
        target = data.split(':', 1)[1]
        if str(uid) == target:
            link = f'https://t.me/{BOT_USERNAME}?start=ref_{uid}' if BOT_USERNAME else ''
            bot.answer_callback_query(q.id, link if link else sc('NOT CONFIGURED.'), show_alert=True)
        else:
            bot.answer_callback_query(q.id, sc('NOT YOUR LINK.'), show_alert=True)
        return

    # ---- settings actions ----
    if data == 's:theme':
        themes = ['classic', 'neon', 'stealth', 'gold']
        st = user_settings(uid)
        cur = st['theme']
        nxt = themes[(themes.index(cur) + 1) % len(themes)] if cur in themes else themes[0]
        with conn() as c:
            c.execute('UPDATE user_settings SET theme=?,updated=? WHERE uid=?', (nxt, datetime.now(TZ).isoformat(), uid))
        bot.answer_callback_query(q.id, sc(f'THEME → {nxt.upper()}'))
        edit_callback_message(q, settings_text(uid), q.message.chat.id, q.message.message_id,
                              reply_markup=settings_kb(), parse_mode='HTML')
        return
    if data == 's:notif':
        st = user_settings(uid)
        nxt = 0 if st['notifications'] else 1
        with conn() as c:
            c.execute('UPDATE user_settings SET notifications=?,updated=? WHERE uid=?', (nxt, datetime.now(TZ).isoformat(), uid))
        bot.answer_callback_query(q.id, sc(f'NOTIFICATIONS {"ON" if nxt else "OFF"}'))
        edit_callback_message(q, settings_text(uid), q.message.chat.id, q.message.message_id,
                              reply_markup=settings_kb(), parse_mode='HTML')
        return
    if data == 's:lang':
        langs = ['en', 'hi']
        st = user_settings(uid)
        cur = st['language']
        nxt = langs[(langs.index(cur) + 1) % len(langs)] if cur in langs else langs[0]
        with conn() as c:
            c.execute('UPDATE user_settings SET language=?,updated=? WHERE uid=?', (nxt, datetime.now(TZ).isoformat(), uid))
        bot.answer_callback_query(q.id, sc(f'LANGUAGE → {nxt.upper()}'))
        edit_callback_message(q, settings_text(uid), q.message.chat.id, q.message.message_id,
                              reply_markup=settings_kb(), parse_mode='HTML')
        return
    if data == 's:bank':
        set_pending(uid, 'set_bankroll')
        bot.answer_callback_query(q.id)
        bot.send_message(uid, sc('SEND NEW STAKE AMOUNT (WHOLE NUMBER). CURRENT STAKE IS USED FOR BANKROLL TRACKING. TYPE /cancel TO CANCEL.'),
                         reply_markup=main_menu_kb(uid))
        return

    # ---- owner actions ----
    if data in ('o:grant', 'o:revoke'):
        if uid not in OWNER_IDS:
            bot.answer_callback_query(q.id, sc('OWNER ONLY.'), show_alert=True); return
        set_pending(uid, 'grant_permission' if data == 'o:grant' else 'revoke_permission')
        bot.answer_callback_query(q.id)
        bot.send_message(uid, sc('SEND THE USER ID TO ' + ('GRANT' if data == 'o:grant' else 'REVOKE') + ' CHANNEL AND AUTOMATION ACCESS.'))
        return
    if data == 'o:gates':
        if uid not in OWNER_IDS:
            bot.answer_callback_query(q.id, sc('OWNER ONLY.'), show_alert=True); return
        bot.answer_callback_query(q.id)
        edit_callback_message(q, sc('🚪 GATE CHANNELS'), q.message.chat.id, q.message.message_id,
                              reply_markup=gates_kb())
        return
    if data == 'o:addgate':
        if uid not in OWNER_IDS:
            bot.answer_callback_query(q.id, sc('OWNER ONLY.'), show_alert=True); return
        set_pending(uid, 'add_gate')
        bot.answer_callback_query(q.id)
        bot.send_message(uid, sc('SEND: CHANNEL_ID | DISPLAY NAME | INVITE URL. BOT MUST BE ADMIN.'))
        return
    if data.startswith('delgate:'):
        if uid not in OWNER_IDS:
            bot.answer_callback_query(q.id, sc('OWNER ONLY.'), show_alert=True); return
        cid = data.split(':', 1)[1]
        with conn() as c:
            c.execute('DELETE FROM gates WHERE chat_id=?', (cid,))
        bot.answer_callback_query(q.id, sc('GATE REMOVED.'))
        bot.edit_message_reply_markup(q.message.chat.id, q.message.message_id, reply_markup=gates_kb())
        return
    if data == 'o:bcast':
        if uid not in OWNER_IDS:
            bot.answer_callback_query(q.id, sc('OWNER ONLY.'), show_alert=True); return
        set_pending(uid, 'broadcast')
        bot.answer_callback_query(q.id)
        bot.send_message(uid, sc('SEND THE BROADCAST MESSAGE NOW.'))
        return
    if data == 'o:users':
        if uid not in OWNER_IDS:
            bot.answer_callback_query(q.id, sc('OWNER ONLY.'), show_alert=True); return
        with conn() as c:
            users = c.execute('SELECT count(*) FROM users').fetchone()[0]
            blocked = c.execute('SELECT count(*) FROM users WHERE blocked=1').fetchone()[0]
            auto = c.execute('SELECT count(*) FROM users WHERE auto_on=1').fetchone()[0]
        bot.answer_callback_query(q.id)
        edit_callback_message(q, f"<b>👥 USERS</b>\nTOTAL: {users}\nBLOCKED: {blocked}\nAUTO-ON: {auto}",
                              q.message.chat.id, q.message.message_id, reply_markup=back_kb('m:own'), parse_mode='HTML')
        return
    if data == 'o:boards':
        if uid not in OWNER_IDS:
            bot.answer_callback_query(q.id, sc('OWNER ONLY.'), show_alert=True); return
        bot.answer_callback_query(q.id)
        edit_callback_message(q, board_channels_report(), q.message.chat.id, q.message.message_id,
                              reply_markup=back_kb('m:own'), parse_mode='HTML')
        return
    if data == 'o:stats':
        if uid not in OWNER_IDS:
            bot.answer_callback_query(q.id, sc('OWNER ONLY.'), show_alert=True); return
        with conn() as c:
            preds = c.execute('SELECT count(*) FROM predictions').fetchone()[0]
            settled = c.execute('SELECT count(*) FROM predictions WHERE actual IS NOT NULL').fetchone()[0]
            gates_n = c.execute('SELECT count(*) FROM gates').fetchone()[0]
            req = c.execute('SELECT count(*) FROM join_requests').fetchone()[0]
        bot.answer_callback_query(q.id)
        edit_callback_message(q, f"<b>📊 SYSTEM STATS</b>\nPREDICTIONS: {preds}\nSETTLED: {settled}\nGATES: {gates_n}\nJOIN REQUESTS: {req}",
                              q.message.chat.id, q.message.message_id, reply_markup=back_kb('m:own'), parse_mode='HTML')
        return

    # unknown callback
    bot.answer_callback_query(q.id)

def callback_router(q):
    """Ensure unexpected callback failures still dismiss Telegram's loading spinner."""
    try:
        return _callback_router(q)
    except Exception as exc:
        log.exception('Callback handler failed for %r: %s', getattr(q, 'data', None), exc)
        try:
            bot.answer_callback_query(q.id, sc('ACTION FAILED. PLEASE TRY AGAIN.'), show_alert=True)
        except Exception:
            pass

bot.callback_query_handler(func=lambda q: True)(callback_router)

@bot.chat_join_request_handler()
def on_join_request(req):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO join_requests(user_id,chat_id,requested_at) VALUES(?,?,?)",
                  (req.from_user.id, str(req.chat.id), datetime.now(TZ).isoformat()))
    log.info("Join request recorded (not approved): %s -> %s", req.from_user.id, req.chat.id)

@bot.chat_member_handler()
def on_member(update):
    if update.chat.type != 'channel':
        return
    old, new = update.old_chat_member.status, update.new_chat_member.status
    if old in ('member', 'administrator', 'creator', 'restricted') and new in ('left', 'kicked'):
        user = update.old_chat_member.user
        if user.is_bot:
            return
        try:
            caption = f"👋 <b>{sc(user.first_name or 'FRIEND')}</b>, {sc('we noticed you left our channel. You can join again anytime.')}"
            links = [g for g in gates()]
            kb = types.InlineKeyboardMarkup(row_width=2)
            _grid(kb, [types.InlineKeyboardButton(sc('REJOIN ' + g['title']), url=g['url'], style="success")
                       for g in links])
            if LOGO.exists():
                with LOGO.open('rb') as im:
                    bot.send_photo(user.id, im, caption=caption, reply_markup=kb)
            else:
                bot.send_message(user.id, caption, reply_markup=kb)
        except Exception as e:
            log.info("leave DM unavailable for %s: %s", user.id, e)

# --- text handler (commands + pending flows + menu labels) ------------
@bot.message_handler(content_types=['text'])
def text_handler(m):
    uid = m.from_user.id
    upsert_user(m.from_user)
    text = (m.text or '').strip()
    norm = text.casefold()
    command = (norm.split(maxsplit=1) or [''])[0].split('@', 1)[0]
    if command in ('/grant', '/revoke', '/admin', '/addgate', '/removegate', '/broadcast', '/boards', '/channels'):
        if uid not in OWNER_IDS:
            bot.send_message(uid, sc('OWNER ONLY.')); return
        bits = text.split(maxsplit=1)
        if command == '/grant' or command == '/revoke':
            if len(bits) != 2 or not bits[1].isdigit():
                bot.send_message(uid, sc('USAGE: /grant USER_ID or /revoke USER_ID')); return
            target = int(bits[1])
            if command == '/grant':
                grant_channel_permission(target, uid)
                bot.send_message(uid, sc(f'ACCESS GRANTED TO {target}.'), reply_markup=main_menu_kb(uid))
            else:
                revoke_channel_permission(target)
                bot.send_message(uid, sc(f'ACCESS REVOKED FOR {target}; AUTO AND SCHEDULE DISABLED.'), reply_markup=main_menu_kb(uid))
        elif command == '/admin':
            with conn() as c:
                users_n = c.execute('SELECT count(*) FROM users').fetchone()[0]
                req_n = c.execute('SELECT count(*) FROM join_requests').fetchone()[0]
                chan_n = c.execute('SELECT count(*) FROM channels').fetchone()[0]
                chan_o = c.execute('SELECT count(DISTINCT owner_id) FROM channels').fetchone()[0]
            bot.send_message(uid,
                             f"<b>🔒 OWNER PANEL</b>\n\nUSERS: {users_n}\nRECORDED JOIN REQUESTS: {req_n}\n"
                             f"GATE CHANNELS: {len(gates())}\nBOARD CHANNELS: {chan_n} (OWNED BY {chan_o} USER{'S' if chan_o != 1 else ''})\n\n"
                             + sc('TAP BOARD CHANNELS TO SEE EVERY CHANNEL AND ITS OWNER.'),
                             parse_mode='HTML', reply_markup=owner_kb())
        elif command in ('/boards', '/channels'):
            bot.send_message(uid, board_channels_report(), parse_mode='HTML', reply_markup=back_kb('m:own'))
        elif command == '/addgate':
            set_pending(uid, 'add_gate')
            bot.send_message(uid, sc('SEND: CHANNEL_ID | DISPLAY NAME | INVITE URL. BOT MUST BE ADMIN.'))
        elif command == '/removegate':
            if len(bits) != 2:
                bot.send_message(uid, sc('USAGE: /removegate CHANNEL_ID')); return
            with conn() as c: c.execute('DELETE FROM gates WHERE chat_id=?', (bits[1].strip(),))
            bot.send_message(uid, sc('GATE CHANNEL REMOVED.'))
        else:
            set_pending(uid, 'broadcast')
            bot.send_message(uid, sc('SEND THE BROADCAST MESSAGE NOW.'))
        return
    if norm in ('/limits', '/limit'):
        diag = _endpoint_diag()
        state = ('✅ REACHABLE' if diag['reachable'] else '❌ NOT REACHABLE')
        txt = (f"<b>📏 FILE LIMITS</b>\n\n"
               f"<b>MODE:</b> {LIMIT_MODE}\n"
               f"<b>RECEIVE FILE:</b> {LIMIT_TXT}\n"
               f"<b>SEND FILE:</b> {UPLOAD_TXT}\n")
        if uid in OWNER_IDS:
            txt += (f"<b>ENDPOINT:</b> {html.escape(_endpoint_safe(diag['endpoint']))}\n"
                    f"<b>FOUND VIA:</b> {html.escape(diag['source'])}\n"
                    f"<b>STATE:</b> {state}\n"
                    f"<b>DETAIL:</b> {html.escape(diag['detail'])}\n")
        txt += "\n"
        if LOCAL_API:
            txt += sc('SELF-HOSTED BOT API SERVER IN USE.')
        else:
            txt += sc('CLOUD BOT API: 20MB RECEIVE / 50MB SEND FOR EVERY BOT.')
            if uid in OWNER_IDS:
                txt += "\n\n" + sc('OWNER: TO GET 2000MB, DEPLOY THE BOTAPI SERVICE, THEN ON THIS '
                                     'SERVICE ADD TELEGRAM_BOTAPI_HOST WITH VALUE '
                                     '${{NAME.RAILWAY_PRIVATE_DOMAIN}}. SEND /findapi TO SEE WHAT '
                                     'THIS CONTAINER SEES.')
        bot.send_message(uid, txt, reply_markup=main_menu_kb(uid))
        return
    if norm in ('/findapi', '/endpoint'):
        if uid not in OWNER_IDS:
            bot.send_message(uid, sc('OWNER ONLY.')); return
        diag = _endpoint_diag()
        lines = [f"<b>🔌 BOT API ENDPOINT</b>",
                 f"<b>ENDPOINT:</b> {html.escape(_endpoint_safe(diag['endpoint']))}",
                 f"<b>FOUND VIA:</b> {html.escape(diag['source'])}",
                 f"<b>REACHABLE:</b> {'YES' if diag['reachable'] else 'NO'}",
                 f"<b>DETAIL:</b> {html.escape(diag['detail'])}", "",
                 "<b>RAILWAY VALUES SEEN HERE:</b>"]
        hints = _railway_hints()
        lines.append(html.escape("\n".join(hints)) if hints else "none")
        lines += ["", sc('TO CONNECT: OPEN THE API SERVICE, COPY ITS NAME FROM THE PROJECT CANVAS, '
                         'THEN ON THIS SERVICE ADD TELEGRAM_BOTAPI_HOST WITH VALUE '
                         '${{THAT-NAME.RAILWAY_PRIVATE_DOMAIN}} AND REDEPLOY.')]
        bot.send_message(uid, "\n".join(lines))
        return
    if norm == '/cancel':
        clear_pending(uid)
        bot.send_message(uid, sc('CANCELLED.'), reply_markup=main_menu_kb(uid))
        return
    if access_prompt(uid, uid):
        return
    mode = get_pending(uid)

    if mode in ('grant_permission', 'revoke_permission'):
        if uid not in OWNER_IDS:
            clear_pending(uid); bot.send_message(uid, sc('OWNER ONLY.')); return
        if not text.isdigit():
            bot.send_message(uid, sc('SEND A NUMERIC USER ID, OR /cancel.')); return
        target = int(text)
        if mode == 'grant_permission':
            grant_channel_permission(target, uid)
            bot.send_message(uid, sc(f'CHANNEL AND AUTOMATION ACCESS GRANTED TO {target}.'), reply_markup=main_menu_kb(uid))
        else:
            revoke_channel_permission(target)
            bot.send_message(uid, sc(f'ACCESS REVOKED FOR {target}; AUTO AND SCHEDULE DISABLED.'), reply_markup=main_menu_kb(uid))
        clear_pending(uid)
        return
    # ---- pending flows ----
    if (mode in ('add_channel', 'remove_channel', 'set_time', 'channel_auto', 'channel_time_target') or (mode or '').startswith('set_channel_time:')) and not can_manage_channels(uid):
        clear_pending(uid)
        bot.send_message(uid, sc('OWNER PERMISSION REQUIRED.'))
        return
    if mode in ('channel_auto', 'channel_time_target'):
        raw_channel = normalize_chat(text)
        if not raw_channel:
            bot.send_message(uid, sc('SEND A SAVED CHANNEL @USERNAME OR -100 ID, OR /cancel.'))
            return
        canonical = raw_channel
        try:
            canonical = str(bot.get_chat(raw_channel).id)
        except Exception:
            pass
        with conn() as c:
            channel = c.execute('SELECT chat_id,title,auto_on FROM channels WHERE owner_id=? AND chat_id IN (?,?) AND active=1',
                                (uid, raw_channel, canonical)).fetchone()
        if not channel:
            bot.send_message(uid, sc('CHANNEL NOT FOUND OR INACTIVE. ADD IT FIRST, THEN TRY AGAIN.'))
            return
        clear_pending(uid)
        if mode == 'channel_auto':
            if channel['auto_on']:
                with conn() as c:
                    c.execute('UPDATE channels SET auto_on=0,auto_waiting=0 WHERE owner_id=? AND chat_id=?', (uid, channel['chat_id']))
                send_sticker_safely(channel['chat_id'], SESSION_STOP_STICKER_ID, 'session stop')
                bot.send_message(uid, sc(f'AUTO PREDICTION STOPPED FOR {channel["title"]}.'), reply_markup=channels_kb(uid))
                return
            if not available(uid):
                needed = referrals_needed(uid)
                bot.send_message(uid, sc(f'INVITE {needed} MORE REFERRALS TO UNLOCK THE NEXT {FREE_LIMIT}-PREDICTION BLOCK.'),
                                 reply_markup=referral_markup(uid))
                return
            if not send_sticker_safely(channel['chat_id'], CHANNEL_START_STICKER_ID, 'session start'):
                bot.send_message(uid, sc('COULD NOT SEND THE START STICKER. CHECK CHANNEL BOT ADMIN PERMISSIONS.'),
                                 reply_markup=channels_kb(uid))
                return
            with conn() as c:
                c.execute('UPDATE channels SET auto_on=1,auto_waiting=0,active=1 WHERE owner_id=? AND chat_id=?', (uid, channel['chat_id']))
            send_channel_stop_prompt(uid, channel['chat_id'], channel['title'])
            bot.send_message(uid, sc(f'AUTO PREDICTION STARTED IN {channel["title"]}.'), reply_markup=channels_kb(uid))
            return
        set_pending(uid, f'set_channel_time:{channel["chat_id"]}')
        bot.send_message(uid, sc(f'SEND DAILY 24-HOUR TIMES FOR {channel["title"]}, SUCH AS 09:30, 18:45. SEND CLEAR TO REMOVE THE SCHEDULE.'),
                         reply_markup=channels_kb(uid))
        return
    if mode == 'add_channel':
        if not can_add_channel(uid):
            clear_pending(uid)
            bot.send_message(uid, sc(channel_unlock_message(uid)), reply_markup=referral_markup(uid))
            return
        cid = normalize_chat(text)
        if not cid:
            bot.send_message(uid, sc('SEND @CHANNELUSERNAME OR NUMERIC -100 CHANNEL ID. SEND /cancel TO CANCEL.'))
            return
        try:
            chat = bot.get_chat(cid)
            member = bot.get_chat_member(chat.id, BOT_ID)
            if member.status not in ('administrator', 'creator') or (chat.type == 'channel' and not getattr(member, 'can_post_messages', True)):
                bot.send_message(uid, sc('MAKE THE BOT A CHANNEL ADMIN WITH POST MESSAGES PERMISSION, THEN TRY AGAIN.'))
                return
            denied = False
            with conn() as c:
                c.execute('BEGIN IMMEDIATE')
                old_channel = c.execute('SELECT 1 FROM channels WHERE owner_id=? AND chat_id=?',
                                         (uid, str(chat.id))).fetchone()
                if old_channel:
                    c.execute('UPDATE channels SET title=?,active=1 WHERE owner_id=? AND chat_id=?',
                              (chat.title or cid, uid, str(chat.id)))
                else:
                    if not has_channel_permission(uid, c):
                        target, verified = channel_referral_target(uid, c)
                        if verified < target:
                            denied = True
                        else:
                            c.execute('UPDATE users SET channel_slots_used=channel_slots_used+1 WHERE id=?', (uid,))
                    if not denied:
                        c.execute('INSERT INTO channels(owner_id,chat_id,title,active) VALUES(?,?,?,1)',
                                  (uid, str(chat.id), chat.title or cid))
            if denied:
                clear_pending(uid)
                bot.send_message(uid, sc(channel_unlock_message(uid)), reply_markup=referral_markup(uid))
                return
            clear_pending(uid)
            if old_channel:
                message = f'{chat.title or chat.id} IS ALREADY ADDED. USE START AUTO PREDICTION OR SET TIME PREDICTION.'
            else:
                message = (f'CHANNEL ADDED: {chat.title or chat.id}. USE START AUTO PREDICTION OR SET TIME PREDICTION WHEN READY. '
                           f'{channel_unlock_message(uid)}')
            bot.send_message(uid, sc(message), reply_markup=channels_kb(uid))
            return
        except Exception as e:
            log.info("channel add error: %s", e)
            bot.send_message(uid, sc('CANNOT ACCESS THIS CHANNEL. CHECK THE ID AND BOT ADMIN PERMISSIONS.'))
            return
    if mode == 'remove_channel':
        cid = normalize_chat(text)
        if not cid:
            bot.send_message(uid, sc('SEND THE CHANNEL @USERNAME OR -100 ID TO REMOVE. TYPE /cancel TO CANCEL.'))
            return
        try:
            chat = bot.get_chat(cid)
            canonical = str(chat.id)
        except Exception:
            canonical = cid
        with conn() as c:
            existing = c.execute('SELECT chat_id,auto_on,schedule FROM channels WHERE owner_id=? AND chat_id IN (?,?)',
                                  (uid, cid, canonical)).fetchone()
            result = c.execute('DELETE FROM channels WHERE owner_id=? AND chat_id IN (?,?)', (uid, cid, canonical))
        if existing and (existing['auto_on'] or existing['schedule']):
            send_sticker_safely(existing['chat_id'], SESSION_STOP_STICKER_ID, 'channel removal stop')
        clear_pending(uid)
        bot.send_message(uid, sc('CHANNEL REMOVED.' if result.rowcount else 'CHANNEL NOT FOUND ON YOUR BOARD.'), reply_markup=channels_kb(uid))
        return
    if mode and mode.startswith('set_channel_time:'):
        cid = mode.split(':', 1)[1]
        with conn() as c:
            channel = c.execute('SELECT title,schedule,auto_on FROM channels WHERE owner_id=? AND chat_id=?', (uid, cid)).fetchone()
        if not channel:
            clear_pending(uid)
            bot.send_message(uid, sc('CHANNEL NOT FOUND OR NO LONGER OWNED BY YOU.'), reply_markup=main_menu_kb(uid))
            return
        schedule = parse_schedule_times(text)
        if schedule is None:
            bot.send_message(uid, sc('SEND 24-HOUR TIMES, E.G. 09:30, 18:45. TYPE CLEAR OR SKIP TO REMOVE/LEAVE UNSET.'))
            return
        if schedule and not channel['schedule'] and not channel['auto_on']:
            if not send_sticker_safely(cid, CHANNEL_START_STICKER_ID, 'scheduled session start'):
                bot.send_message(uid, sc('COULD NOT SEND THE START STICKER. SCHEDULE WAS NOT ACTIVATED.'),
                                 reply_markup=channels_kb(uid))
                return
        elif not schedule and channel['schedule'] and not channel['auto_on']:
            send_sticker_safely(cid, SESSION_STOP_STICKER_ID, 'scheduled session stop')
        with conn() as c:
            c.execute("UPDATE channels SET schedule=?,last_trigger='' WHERE owner_id=? AND chat_id=?", (schedule, uid, cid))
        if schedule:
            send_channel_stop_prompt(uid, cid, channel['title'])
        clear_pending(uid)
        label = schedule or 'NOT SET'
        bot.send_message(uid, sc(f'SCHEDULE SAVED FOR {channel["title"]}: {label}. EACH TIME POSTS TO THIS CHANNEL.'),
                         reply_markup=channels_kb(uid))
        return
    if mode == 'set_time':
        clear_pending(uid)
        bot.send_message(uid, sc('SCHEDULES ARE NOW PER CHANNEL. OPEN CHANNELS → MY CHANNELS AND USE THE CHANNEL SCHEDULE BUTTON.'), reply_markup=main_menu_kb(uid))
        return
    if mode == 'set_bankroll':
        if not text.isdigit():
            bot.send_message(uid, sc('SEND A WHOLE NUMBER FOR THE STAKE. TYPE /cancel TO CANCEL.'))
            return
        stake = int(text)
        with conn() as c:
            c.execute('UPDATE user_settings SET stake=?,updated=? WHERE uid=?', (stake, datetime.now(TZ).isoformat(), uid))
        clear_pending(uid)
        bot.send_message(uid, sc(f'STAKE SAVED: {stake}'), reply_markup=main_menu_kb(uid))
        return
    if mode == 'add_gate':
        if uid not in OWNER_IDS:
            clear_pending(uid); return
        parts = [x.strip() for x in text.split('|', 2)]
        if len(parts) != 3 or not parts[2].startswith('http'):
            bot.send_message(uid, sc('FORMAT: CHANNEL_ID | DISPLAY NAME | INVITE URL'))
            return
        cid = normalize_chat(parts[0])
        if not cid:
            bot.send_message(uid, sc('INVALID CHANNEL ID.')); return
        try:
            chat = bot.get_chat(cid)
            member = bot.get_chat_member(chat.id, BOT_ID)
            if member.status not in ('administrator', 'creator'):
                raise ValueError('bot must be admin')
            with conn() as c:
                c.execute("INSERT OR REPLACE INTO gates(chat_id,title,url) VALUES(?,?,?)", (str(chat.id), parts[1], parts[2]))
            clear_pending(uid)
            bot.send_message(uid, sc('GATE CHANNEL SAVED. THE BOT ONLY RECORDS JOIN REQUESTS; IT NEVER APPROVES THEM.'), reply_markup=main_menu_kb(uid))
            return
        except Exception as e:
            log.info('gate channel error %s', e)
            bot.send_message(uid, sc('CHECK THE CHANNEL ID AND MAKE THE BOT ADMIN.')); return
    if mode == 'broadcast':
        clear_pending(uid)
        if uid not in OWNER_IDS:
            return
        with conn() as c:
            ids = [x['id'] for x in c.execute('SELECT id FROM users WHERE blocked=0')]
        sent = 0
        for target in ids:
            try:
                bot.send_message(target, html.escape(text)); sent += 1
            except ApiTelegramException as exc:
                if getattr(exc, 'error_code', None) == 429:
                    match = re.search(r'retry after\s+(\d+)', getattr(exc, 'description', '') or '', re.I)
                    time.sleep(max(1, int(match.group(1)) + 1) if match else 5)
                    try:
                        bot.send_message(target, html.escape(text)); sent += 1
                    except Exception:
                        pass
                else:
                    log.info('Broadcast to %s failed: %s', target, exc)
            except Exception as e:
                log.info('Broadcast to %s failed: %s', target, e)
            time.sleep(0.04)
        bot.send_message(uid, sc(f'BROADCAST SENT TO {sent} USERS.'), reply_markup=main_menu_kb(uid))
        return
    if mode == 'strategy':
        key = text.strip().lower()
        if key not in STRATEGIES and key != 'ensemble':
            bot.send_message(uid, sc('INVALID STRATEGY. USE: ensemble, freq, momentum, cluster, zigzag, dragon, anti'))
            return
        with conn() as c:
            c.execute('UPDATE user_settings SET strategy=?,updated=? WHERE uid=?', (key if key != 'ensemble' else 'ensemble', datetime.now(TZ).isoformat(), uid))
        clear_pending(uid)
        bot.send_message(uid, sc(f'STRATEGY → {key.upper()}'), reply_markup=main_menu_kb(uid))
        return

    # ---- menu label shortcuts (reply keyboard / inline labels) ----
    if norm in (sc('MY CHANNELS').casefold(), 'my channels'):
        bot.send_message(uid, channels_text(uid), parse_mode='HTML', reply_markup=main_menu_kb(uid))
        return
    if norm in (sc('ADD CHANNEL').casefold(), 'add channel'):
        if not can_manage_channels(uid):
            bot.send_message(uid, sc('OWNER PERMISSION REQUIRED.'), reply_markup=main_menu_kb(uid)); return
        set_pending(uid, 'add_channel')
        bot.send_message(uid, sc('SEND YOUR CHANNEL @USERNAME OR -100 CHANNEL ID. ADD THE BOT AS ADMIN FIRST. TYPE /cancel TO CANCEL.'), reply_markup=main_menu_kb(uid))
        return
    if norm in (sc('REMOVE CHANNEL').casefold(), 'remove channel'):
        if not can_manage_channels(uid):
            bot.send_message(uid, sc('OWNER PERMISSION REQUIRED.'), reply_markup=main_menu_kb(uid)); return
        set_pending(uid, 'remove_channel')
        bot.send_message(uid, sc('SEND THE CHANNEL @USERNAME OR -100 ID TO REMOVE FROM YOUR BOARD. TYPE /cancel TO CANCEL.'), reply_markup=main_menu_kb(uid))
        return
    if norm in (sc('START AUTO PREDICTION').casefold(), 'start auto prediction'):
        if not can_manage_channels(uid):
            bot.send_message(uid, sc('OWNER PERMISSION REQUIRED.'), reply_markup=main_menu_kb(uid)); return
        set_pending(uid, 'channel_auto')
        bot.send_message(uid, sc('SEND THE CHANNEL @USERNAME OR -100 ID TO START OR STOP AUTO PREDICTION. TYPE /cancel TO CANCEL.'),
                         reply_markup=channels_kb(uid))
        return
    if norm in (sc('SET TIME PREDICTION').casefold(), 'set time prediction'):
        if not can_manage_channels(uid):
            bot.send_message(uid, sc('OWNER PERMISSION REQUIRED.'), reply_markup=main_menu_kb(uid)); return
        set_pending(uid, 'channel_time_target')
        bot.send_message(uid, sc('SEND THE CHANNEL @USERNAME OR -100 ID TO SET ITS DAILY PREDICTION TIME. TYPE /cancel TO CANCEL.'),
                         reply_markup=channels_kb(uid))
        return
    if norm in (sc('REFERRAL LINK').casefold(), 'referral link'):
        if not BOT_USERNAME:
            bot.send_message(uid, sc('REFERRAL LINK NOT CONFIGURED. OWNER MUST SET BOT_USERNAME IN RAILWAY VARIABLES.'), reply_markup=main_menu_kb(uid)); return
        bot.send_message(uid, referral_link_caption(uid),
                         reply_markup=referral_markup(uid), disable_web_page_preview=True, parse_mode='HTML')
        return
    if norm in (sc('TOP REFERRALS').casefold(), 'top referrals', sc('TOP UNLOCKED PREDICTIONS').casefold(), 'top unlocked predictions'):
        with conn() as c:
            rows = c.execute('SELECT u.first_name,count(r.invitee) AS referrals FROM users u JOIN referrals r ON r.referrer=u.id GROUP BY u.id').fetchall()
        ranked = sorted(((r['first_name'] or 'USER', (r['referrals'] // REFERRALS_REQUIRED) * FREE_LIMIT, r['referrals'])
                         for r in rows), key=lambda item: (-item[1], -item[2], item[0].casefold()))
        body = '\n'.join(f"{i}. {sc(name)} — {unlocked} {sc('PREDICTIONS UNLOCKED')}"
                          for i, (name, unlocked, _refs) in enumerate(ranked[:10], 1) if unlocked > 0)
        body = body or sc('NO PREDICTION BLOCKS UNLOCKED YET.')
        bot.send_message(uid, '<b>🏆 ' + sc('TOP UNLOCKED PREDICTIONS') + '</b>\n\n' + body,
                         parse_mode='HTML', reply_markup=referrals_kb(uid))
        return
    if norm in (sc('MY STATUS').casefold(), 'my status'):
        u = user_info(uid)
        st = user_stats(uid)
        with conn() as c:
            channels = c.execute('SELECT count(*) FROM channels WHERE owner_id=? AND active=1', (uid,)).fetchone()[0]
            auto_channels = c.execute('SELECT count(*) FROM channels WHERE owner_id=? AND active=1 AND auto_on=1', (uid,)).fetchone()[0]
            schedules = c.execute("SELECT title,schedule FROM channels WHERE owner_id=? AND active=1 AND schedule<>'' ORDER BY id", (uid,)).fetchall()
        schedule_summary = '; '.join(f"{r['title']}: {r['schedule']}" for r in schedules) or 'NOT SET'
        winrate = round(100 * st['wins'] / st['total'], 1) if st['total'] else 0.0
        bot.send_message(uid, sc(f'FREE PREDICTIONS LEFT THIS BLOCK: {prediction_block_remaining(uid)}\nREFERRALS: {referral_count(uid)} (PENDING VERIFICATION: {pending_referral_count(uid)}; NEXT BLOCK NEEDS {referrals_needed(uid)})\nCHANNELS: {channels}\nCHANNEL UNLOCK: {channel_unlock_message(uid)}\nAUTO CHANNELS: {auto_channels}\nPRIVATE AUTO: {"ON" if u["auto_on"] else "OFF"}\nCHANNEL TIMES: {schedule_summary}\nWIN RATE: {winrate}%\nSTREAK: {st["current_streak"]}'), reply_markup=main_menu_kb(uid))
        return
    if norm in (sc('OWNER PANEL').casefold(), 'owner panel') and uid in OWNER_IDS:
        with conn() as c:
            users = c.execute('SELECT count(*) FROM users').fetchone()[0]
            req = c.execute('SELECT count(*) FROM join_requests').fetchone()[0]
        kb = types.InlineKeyboardMarkup(row_width=2)
        _grid(kb, [types.InlineKeyboardButton(sc('ADD GATE CHANNEL'), callback_data='admin_addgate', style="success"),
                   types.InlineKeyboardButton(sc('BROADCAST MESSAGE'), callback_data='admin_broadcast', style="success"),
                   types.InlineKeyboardButton(sc('LIST GATE CHANNELS'), callback_data='admin_showgates', style="success")])
        bot.send_message(uid, sc(f'OWNER PANEL\nUSERS: {users}\nRECORDED JOIN REQUESTS: {req}\nGATE CHANNELS: {len(gates())}\n\nCOMMANDS: /removegate CHANNEL_ID, /broadcast'), reply_markup=kb)
        return
    if command == '/stats':
        st = user_stats(uid)
        winrate = round(100 * st['wins'] / st['total'], 1) if st['total'] else 0.0
        bot.send_message(uid,
                         f"<b>📊 MY STATS</b>\n\n"
                         f"TOTAL: {st['total']}  WINS: {st['wins']}  LOSSES: {st['losses']}\n"
                         f"WIN RATE: {winrate}%\n"
                         f"CURRENT STREAK: {st['current_streak']}  MAX: {st['max_streak']}\n"
                         f"LAST RESULT: {st['last_result'] or 'N/A'}",
                         parse_mode='HTML', reply_markup=main_menu_kb(uid))
        return
    if norm.startswith('/strategy'):
        bits = text.split(maxsplit=1)
        if len(bits) < 2:
            bot.send_message(uid, sc('USAGE: /strategy <ensemble|freq|momentum|cluster|zigzag|dragon|anti>'), reply_markup=main_menu_kb(uid)); return
        key = bits[1].strip().lower()
        if key not in STRATEGIES and key != 'ensemble':
            bot.send_message(uid, sc('INVALID STRATEGY. USE: ensemble, freq, momentum, cluster, zigzag, dragon, anti'), reply_markup=main_menu_kb(uid)); return
        with conn() as c:
            c.execute('UPDATE user_settings SET strategy=?,updated=? WHERE uid=?', (key, datetime.now(TZ).isoformat(), uid))
        bot.send_message(uid, sc(f'STRATEGY → {key.upper()}'), reply_markup=main_menu_kb(uid))
        return
    if norm.startswith('/fav'):
        bits = text.split(maxsplit=1)
        if len(bits) < 2 or not bits[1].isdigit():
            bot.send_message(uid, sc('USAGE: /fav <ISSUE_NUMBER> [NOTE]'), reply_markup=main_menu_kb(uid)); return
        issue = bits[1]
        note = bits[2] if len(bits) > 2 else ''
        with conn() as c:
            c.execute('INSERT OR REPLACE INTO user_favorites(uid,issue,note) VALUES(?,?,?)', (uid, issue, note))
        bot.send_message(uid, sc(f'FAVORITE SAVED: #{issue[-5:]}'), reply_markup=main_menu_kb(uid))
        return

    # legacy owner callbacks retained as text commands
    if norm in (sc('ADD GATE CHANNEL').casefold(), 'add gate channel') and uid in OWNER_IDS:
        set_pending(uid, 'add_gate')
        bot.send_message(uid, sc('SEND: CHANNEL_ID | DISPLAY NAME | INVITE URL. BOT MUST BE ADMIN.'))
        return
    if norm in (sc('BROADCAST MESSAGE').casefold(), 'broadcast message') and uid in OWNER_IDS:
        set_pending(uid, 'broadcast')
        bot.send_message(uid, sc('SEND THE BROADCAST MESSAGE NOW.'))
        return
    if norm in (sc('LIST GATE CHANNELS').casefold(), 'list gate channels') and uid in OWNER_IDS:
        data = '\n'.join(f"{g['title']} — {g['chat_id']}" for g in gates()) or 'NO GATE CHANNELS CONFIGURED'
        bot.send_message(uid, sc('GATE CHANNELS\n' + data), reply_markup=main_menu_kb(uid))
        return

    bot.send_message(uid, sc('USE A BUTTON BELOW OR /help.'), reply_markup=main_menu_kb(uid))

@bot.message_handler(commands=['addgate', 'removegate', 'broadcast', 'admin', 'grant', 'revoke'])
def owner_commands(m):
    uid = m.from_user.id
    if uid not in OWNER_IDS:
        bot.send_message(uid, sc('OWNER ONLY.')); return
    command = m.text.split()[0].lower()
    if command == '/addgate':
        set_pending(uid, 'add_gate')
        bot.send_message(uid, sc('SEND: CHANNEL_ID | DISPLAY NAME | INVITE URL. BOT MUST BE ADMIN.'))
    elif command == '/removegate':
        bits = m.text.split(maxsplit=1)
        if len(bits) < 2:
            bot.send_message(uid, sc('USAGE: /removegate CHANNEL_ID')); return
        with conn() as c:
            c.execute('DELETE FROM gates WHERE chat_id=?', (bits[1].strip(),))
        bot.send_message(uid, sc('GATE CHANNEL REMOVED.'))
    elif command in ('/grant', '/revoke'):
        bits = m.text.split(maxsplit=1)
        if len(bits) < 2 or not bits[1].isdigit():
            bot.send_message(uid, sc('USAGE: /grant USER_ID or /revoke USER_ID')); return
        target = int(bits[1])
        if command == '/grant':
            grant_channel_permission(target, uid)
            bot.send_message(uid, sc(f'ACCESS GRANTED TO {target}.'))
        else:
            revoke_channel_permission(target)
            bot.send_message(uid, sc(f'ACCESS REVOKED FOR {target}; AUTO AND SCHEDULE DISABLED.'))
    elif command == '/broadcast':
        set_pending(uid, 'broadcast')
        bot.send_message(uid, sc('SEND THE BROADCAST MESSAGE NOW.'))
    else:
        bot.send_message(uid, sc('OWNER COMMANDS: /addgate, /removegate CHAT_ID, /broadcast, /grant USER_ID, /revoke USER_ID'))

# --- favorite save callback ----
@bot.callback_query_handler(func=lambda q: q.data and q.data.startswith('favadd:'))
def fav_add(q):
    uid = q.from_user.id
    issue = q.data.split(':', 1)[1]
    with conn() as c:
        c.execute('INSERT OR REPLACE INTO user_favorites(uid,issue,note) VALUES(?,?,?)', (uid, issue, ''))
    bot.answer_callback_query(q.id, sc(f'FAVORITE SAVED: #{issue[-5:]}'))

# --- scheduler & polling ----------------------------------------------
stop = threading.Event()

def polling_loop():
    offset = None
    backoff = 30
    allowed = ['message', 'callback_query', 'chat_member', 'chat_join_request']
    log.info('Polling Telegram with a 55s long poll; waiting for updates...')
    while not stop.is_set():
        try:
            updates = bot.get_updates(offset=offset, timeout=60, long_polling_timeout=55, allowed_updates=allowed)
            if updates:
                log.info('Received %s update(s): %s', len(updates), ','.join(str(u.update_id) for u in updates))
                offset = updates[-1].update_id + 1
                bot.process_new_updates(updates)
            backoff = 30
        except ApiTelegramException as exc:
            code = getattr(exc, 'error_code', None)
            description = getattr(exc, 'description', '') or str(exc)
            if code == 429:
                match = re.search(r"retry after\s+(\d+)", description, re.IGNORECASE)
                delay = max(1, int(match.group(1)) + 1) if match else backoff
                backoff = max(backoff, delay)
                log.warning('Telegram polling rate-limited (%s); waiting %s seconds.', description, delay)
            elif code == 409:
                delay = 10
                log.error('Telegram polling conflict: another getUpdates client or a webhook is using this token. Retrying in %s seconds', delay)
                if not SKIP_DELETE_WEBHOOK:
                    try:
                        telegram_startup_call('deleteWebhook',
                                              lambda: bot.delete_webhook(drop_pending_updates=False), attempts=1)
                    except Exception as exc:
                        log.warning('Could not clear webhook during conflict: %s', exc)
            elif code and 400 <= code < 500:
                log.critical('Telegram polling stopped on non-retryable API error: %s', description)
                return
            else:
                delay = backoff
                log.warning('Telegram polling API error (%s); retrying in %s seconds', description, delay)
                backoff = min(backoff * 2, 300)
            stop.wait(delay)
        except Exception as exc:
            log.warning('Telegram polling network error (%s); retrying in %s seconds', exc, backoff)
            stop.wait(backoff)
            backoff = min(backoff * 2, 300)

def scheduler_loop():
    history_cache = None
    last_fetch = 0
    owner_ids = tuple(OWNER_IDS)
    placeholders = ','.join('?' for _ in owner_ids) or 'NULL'
    permission_filter = f'(u.id IN ({placeholders}) OR p.user_id IS NOT NULL)'
    while not stop.is_set():
        try:
            with conn() as c:
                auto_users = c.execute('SELECT * FROM users WHERE blocked=0 AND auto_on=1').fetchall()
                managed_channels = c.execute(
                    'SELECT ch.*,u.id AS user_id FROM channels ch '
                    'JOIN users u ON u.id=ch.owner_id '
                    'LEFT JOIN channel_permissions p ON p.user_id=u.id '
                    f'WHERE ch.active=1 AND (ch.auto_on=1 OR ch.schedule<>"") AND u.blocked=0 AND {permission_filter}',
                    owner_ids
                ).fetchall()
            with conn() as c:
                pending_result = c.execute(
                    'SELECT 1 FROM predictions p WHERE p.actual IS NULL AND EXISTS '
                    '(SELECT 1 FROM prediction_deliveries d WHERE d.user_id=p.user_id AND d.issue=p.issue) LIMIT 1'
                ).fetchone() is not None
            if (auto_users or managed_channels or pending_result) and (history_cache is None or time.time() - last_fetch >= 5):
                history_cache = fetch_history()
                settle_results(history_cache)
                last_fetch = time.time()
            if history_cache:
                now = datetime.now(TZ)
                day = now.strftime('%Y-%m-%d')
                hhmm = now.strftime('%H:%M')
                for user in auto_users:
                    uid = user['id']
                    current_user = user_info(uid)
                    if not current_user or not current_user['auto_on']:
                        continue
                    if not available(uid):
                        set_private_auto_waiting(uid, True)
                        continue
                    set_private_auto_waiting(uid, False)
                    missing = check_gate(uid)
                    if missing:
                        with conn() as c:
                            c.execute('UPDATE users SET auto_on=0 WHERE id=?', (uid,))
                        try:
                            bot.send_message(uid, sc('AUTO PREDICTION STOPPED. JOIN THE REQUIRED CHANNELS AND RESTART.'),
                                             reply_markup=join_markup(missing))
                        except Exception:
                            pass
                        continue
                    try:
                        send_prediction(uid, history_cache, dm_only=True, auto_mode=True, gate_checked=True)
                    except Exception as e:
                        log.warning('private auto prediction failed for %s: %s', uid, e)
                for channel in managed_channels:
                    uid, cid = channel['user_id'], channel['chat_id']
                    if channel['auto_on']:
                        if not available(uid):
                            set_channel_auto_waiting(uid, cid, True)
                        else:
                            set_channel_auto_waiting(uid, cid, False)
                            try:
                                send_prediction(uid, history_cache, target_channel_id=cid)
                            except Exception as e:
                                log.warning('channel auto prediction failed owner=%s channel=%s: %s', uid, cid, e)
                    times = (channel['schedule'] or '').split(',')
                    trigger = f'{day} {hhmm}'
                    if hhmm in times and channel['last_trigger'] != trigger:
                        try:
                            send_prediction(uid, history_cache, target_channel_id=cid)
                        except Exception as e:
                            log.warning('scheduled prediction failed owner=%s channel=%s: %s', uid, cid, e)
                        with conn() as c:
                            c.execute('UPDATE channels SET last_trigger=? WHERE owner_id=? AND chat_id=?',
                                      (trigger, uid, cid))
        except Exception as e:
            log.warning('scheduler: %s', e)
        stop.wait(3)

def record_prediction_delivery(uid, issue, chat_id):
    with conn() as c:
        c.execute('INSERT OR IGNORE INTO prediction_deliveries(user_id,issue,chat_id) VALUES(?,?,?)',
                  (uid, str(issue), str(chat_id)))

def set_private_auto_waiting(uid, waiting):
    value = int(bool(waiting))
    with conn() as c:
        changed = c.execute('UPDATE users SET auto_waiting=? WHERE id=? AND auto_waiting<>?',
                            (value, uid, value)).rowcount
    if not changed:
        return
    if waiting:
        text = sc(f'AUTO PREDICTION PAUSED AT THE {FREE_LIMIT}-PREDICTION BLOCK. INVITE {referrals_needed(uid)} MORE REFERRALS; IT WILL RESUME AUTOMATICALLY AFTER VERIFICATION.')
    else:
        text = sc('REFERRALS VERIFIED. PRIVATE AUTO PREDICTION HAS RESUMED.')
    try:
        bot.send_message(uid, text, reply_markup=referral_markup(uid) if waiting else None)
    except Exception as exc:
        log.info('Could not send private auto quota update to %s: %s', uid, exc)

def set_channel_auto_waiting(uid, chat_id, waiting):
    value = int(bool(waiting))
    with conn() as c:
        changed = c.execute('UPDATE channels SET auto_waiting=? WHERE owner_id=? AND chat_id=? AND auto_waiting<>?',
                            (value, uid, str(chat_id), value)).rowcount
    if not changed:
        return
    if waiting:
        text = sc(f'CHANNEL AUTO PREDICTION PAUSED AT THE {FREE_LIMIT}-PREDICTION BLOCK. INVITE {referrals_needed(uid)} MORE REFERRALS; IT WILL RESUME AUTOMATICALLY AFTER VERIFICATION.')
    else:
        text = sc('REFERRALS VERIFIED. CHANNEL AUTO PREDICTION HAS RESUMED.')
    try:
        bot.send_message(uid, text, reply_markup=referral_markup(uid) if waiting else None)
    except Exception as exc:
        log.info('Could not send channel auto quota update to %s: %s', uid, exc)

def send_prediction(uid, history, target_channel_id=None, dm_only=False, auto_mode=False, gate_checked=False):
    if target_channel_id is not None and not can_manage_channels(uid):
        return False
    u = user_info(uid)
    if not u or u['blocked'] or not history:
        return False
    if not gate_checked and not gate_ok(uid):
        return False
    latest = history[0]
    issue = next_issue_number(latest['issue'])
    with conn() as c:
        saved = c.execute('SELECT guess,confidence FROM predictions WHERE user_id=? AND issue=?', (uid, issue)).fetchone()
        already_sent_dm = (c.execute('SELECT 1 FROM prediction_deliveries WHERE user_id=? AND issue=? AND chat_id=?',
                                      (uid, issue, str(uid))).fetchone() is not None) if dm_only else False
    if dm_only and already_sent_dm:
        return False
    if target_channel_id is not None:
        with conn() as c:
            channel = c.execute(
                'SELECT chat_id,last_issue,auto_on,schedule FROM channels WHERE owner_id=? AND chat_id=? AND active=1',
                (uid, str(target_channel_id))
            ).fetchone()
        if not channel or channel['last_issue'] == issue:
            return False
    else:
        if u['last_issue'] == issue and not (dm_only and saved):
            return False
        if not saved and not available(uid):
            if auto_mode:
                set_private_auto_waiting(uid, True)
            else:
                try:
                    bot.send_message(uid, sc(f'NEXT {FREE_LIMIT}-PREDICTION BLOCK NEEDS {referrals_needed(uid)} MORE REFERRALS.'), reply_markup=referral_markup(uid))
                except Exception:
                    pass
            return False

    if saved:
        guess, confidence = saved['guess'], saved['confidence'] or None
    else:
        if u['last_issue'] == issue:
            return False
        if not available(uid):
            if auto_mode:
                set_private_auto_waiting(uid, True)
            else:
                try:
                    bot.send_message(uid, sc(f'NEXT {FREE_LIMIT}-PREDICTION BLOCK NEEDS {referrals_needed(uid)} MORE REFERRALS.'), reply_markup=referral_markup(uid))
                except Exception:
                    pass
            return False
        nums = [x['number'] for x in reversed(history[:20])]
        with conn() as c:
            p = c.execute("SELECT guess FROM predictions WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
        prev = p['guess'] if p else None
        st = user_settings(uid)
        strat = st['strategy'] if st and st['strategy'] else 'ensemble'
        if strat == 'ensemble':
            # The normal prediction mode now follows the supplied stable TRX logic.
            guess = stable_prediction(issue, nums, prev)
            confidence = 0  # no confidence/accuracy claim is inferred from this heuristic
        else:
            fn, _name = STRATEGIES.get(strat, (_freq_strategy, "Frequency"))
            guess, confidence = fn(nums)
        with conn() as c:
            try:
                c.execute("INSERT INTO predictions(user_id,issue,guess,confidence,created) VALUES(?,?,?,?,?)",
                          (uid, issue, guess, confidence, datetime.now(TZ).isoformat()))
            except sqlite3.IntegrityError:
                return False
            if uid in OWNER_IDS:
                c.execute("UPDATE users SET last_issue=? WHERE id=?", (issue, uid))
            else:
                c.execute("UPDATE users SET free_used=free_used+1,last_issue=? WHERE id=?", (issue, uid))

    text = prediction_text(issue, guess, confidence=confidence or None)
    if dm_only:
        try:
            send_prediction_card(uid, text, reply_markup=auto_stop_kb(uid) if auto_mode else None)
            record_prediction_delivery(uid, issue, uid)
            return True
        except Exception as e:
            log.warning('Could not DM prediction %s: %s', uid, e)
            return False
    if target_channel_id is not None:
        try:
            # Channel posts are content-only; the owner's STOP control is sent in the private bot chat.
            send_prediction_card(str(target_channel_id), text)
            record_prediction_delivery(uid, issue, target_channel_id)
            with conn() as c:
                c.execute('UPDATE channels SET last_issue=? WHERE owner_id=? AND chat_id=?',
                          (issue, uid, str(target_channel_id)))
            return True
        except Exception as e:
            log.warning('Scheduled channel send failed owner=%s channel=%s: %s', uid, target_channel_id, e)
            return False

    try:
        send_prediction_card(uid, text)
        record_prediction_delivery(uid, issue, uid)
    except Exception as e:
        log.warning("Could not DM prediction %s: %s", uid, e)
    with conn() as c:
        targets = c.execute("SELECT chat_id FROM channels WHERE owner_id=? AND active=1", (uid,)).fetchall()
    for target in targets:
        try:
            send_prediction_card(target['chat_id'], text)
            record_prediction_delivery(uid, issue, target['chat_id'])
            with conn() as c:
                c.execute('UPDATE channels SET last_issue=? WHERE owner_id=? AND chat_id=?',
                          (issue, uid, target['chat_id']))
        except Exception as e:
            log.warning("Channel send failed owner=%s channel=%s: %s", uid, target['chat_id'], e)
    return True

def welcome(chat_id, user):
    first = user.first_name or user.username or 'friend'
    caption = f"👋 <b>{sc(f'WELCOME, {first}!')}</b>"
    markup = main_menu_kb(user.id)
    try:
        photos = bot.get_user_profile_photos(user.id, limit=1)
        if photos.total_count:
            f = bot.get_file(photos.photos[0][-1].file_id)
            data = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{f.file_path}", timeout=12).content
            import io
            buf = io.BytesIO(data); buf.name = "profile.jpg"
            bot.send_photo(chat_id, buf, caption=caption, reply_markup=markup)
            return
    except Exception as e:
        log.info("Profile photo fallback: %s", e)
    if LOGO.exists():
        try:
            with LOGO.open('rb') as image:
                bot.send_photo(chat_id, image, caption=caption, reply_markup=markup)
            return
        except Exception as e:
            log.warning("Welcome photo failed: %s", e)
    try:
        bot.send_message(chat_id, caption, reply_markup=markup)
        return
    except Exception as e:
        log.warning("Welcome message with keyboard failed: %s", e)
    try:
        bot.send_message(chat_id, caption)
    except Exception as e:
        log.error("Welcome message failed completely: %s", e)

if __name__ == '__main__':
    init_db()
    acquire_single_instance_lock()
    _start_health_server()
    try:
        log.info('Starting long polling; token_id=%s; owners=%s; database=%s', BOT_ID, sorted(OWNER_IDS), DB_PATH)
        log.info('Bot API: %s (%s)', API_BASE or 'https://api.telegram.org (cloud)', LIMIT_MODE)
        log.info('File limits: receive %s / send %s', LIMIT_TXT, UPLOAD_TXT)
        if LIMIT_CAPPED:
            log.warning(
                'TELEGRAM_MAX_DOWNLOAD_MB/TELEGRAM_MAX_UPLOAD_MB are set higher than the '
                'cloud Bot API allows. Telegram Cloud rejects any bot file over 20MB '
                'download / 50MB upload, so the limits were capped to %s / %s. '
                'To really get 2000MB you MUST deploy the Bot API server '
                '(Dockerfile.botapi) and set TELEGRAM_API_URL=http://<service>.railway.internal:8081',
                LIMIT_TXT, UPLOAD_TXT)
        threading.Thread(target=startup_identity_check, daemon=True, name='startup-identity').start()
        threading.Thread(target=register_command_menu, daemon=True, name='command-menu').start()
        threading.Thread(target=scheduler_loop, daemon=True, name='prediction-scheduler').start()
        polling_loop()
    except KeyboardInterrupt:
        stop.set()
    except Exception:
        log.exception('Bot startup/polling failed')
        raise
