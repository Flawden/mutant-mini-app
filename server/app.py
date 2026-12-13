#!/usr/bin/env python3
"""МУТАНТ API: топ по дням + аналитика.

Stdlib only: http.server + sqlite3. Designed to sit behind nginx on localhost.
Environment:
  PORT                 listen port (default 18086)
  DATA_DIR             database directory (default /var/lib/mutant-api)
  TELEGRAM_BOT_TOKEN   optional, enables Telegram initData validation
"""

import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from collections import deque
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from glob import glob
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "18086"))
DATA_DIR = os.environ.get("DATA_DIR", "/var/lib/mutant-api")
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
WEBHOOK_SECRET = (
    hashlib.sha256(("mutant-webhook:" + BOT_TOKEN).encode()).hexdigest()
    if BOT_TOKEN else ""
)
GAME_LINK = "https://t.me/MutantAppBot/mutant_game"
TG_WELCOME = (
    "🧬 <b>МУТАНТ</b> — змейка, которая мутирует.\n\n"
    "Каждое яблоко меняет тело и правила: разгон, золотые яблоки, порталы "
    "и ещё куча сюрпризов.\n\n"
    "📅 Челлендж дня — одинаковое поле для всех (новый день в 00:00 МСК)\n"
    "🌍 Топ — за день, 7 дней и всё время\n"
    "⚔️ Вызовы друзьям и достижения\n\n"
    "🔔 Раз в день напомню про новый челлендж. Выключить: /stop\n\n"
    "Жми «Играть» и побей мой счёт."
)
TG_HELP = (
    "🎮 <b>Как играть</b>\n"
    "• Стрелки, WASD, свайп или дуга — поворот\n"
    "• Space — пауза\n"
    "• Яблоко = 10 очков, золотое = 30; каждое даёт мутацию\n"
    "• Золотая рамка ×2 умножает очки\n"
    "• Врезался в себя или в стену — забег окончен\n\n"
    "/start — играть · /top — текущий топ · /me — мой счёт · /stop — без напоминаний"
)
TG_TOP_HINT = (
    "🌍 Полный топ — в игре: кнопка «🌍 топ» на старте или после забега.\n"
    "Там переключаются «Классика / Челлендж» и «сегодня / 7 дней / всё время»."
)
TG_NO_REMIND = "Ок, напоминания выключены. Вернуть: /start"
TG_REMIND_ON = (
    "🔔 Готово. Напомню про новый челлендж в 09:00 МСК — одно сообщение в день.\n\n"
    "Выключить: /stop\nИграть: кнопка ниже."
)
DB_PATH = os.path.join(DATA_DIR, "mutant.db")
MAX_BODY = 16 * 1024
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CLIENT_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
EVENT_RE = re.compile(r"^[a-z0-9_]{1,40}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")

SCORE_MIN = 1
SCORE_MAX = 200000
DURATION_MAX = 6 * 3600

db_lock = threading.Lock()


def db():
    conn = sqlite3.connect(DB_PATH, timeout=8)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=8000")
    return conn


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    with closing(db()) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS scores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL,
                mode TEXT NOT NULL,
                player_key TEXT NOT NULL,
                client_id TEXT NOT NULL,
                name TEXT NOT NULL,
                score INTEGER NOT NULL,
                apples INTEGER NOT NULL DEFAULT 0,
                mutations INTEGER NOT NULL DEFAULT 0,
                duration INTEGER NOT NULL DEFAULT 0,
                verified INTEGER NOT NULL DEFAULT 0,
                ts INTEGER NOT NULL,
                UNIQUE(day, mode, player_key)
            );
            CREATE INDEX IF NOT EXISTS idx_scores_board
                ON scores(day, mode, score DESC, ts ASC);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ev TEXT NOT NULL,
                props TEXT NOT NULL DEFAULT '{}',
                ip_hash TEXT NOT NULL DEFAULT '',
                ts INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_ev_ts ON events(ev, ts);
            CREATE TABLE IF NOT EXISTS subs (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_ts INTEGER NOT NULL,
                last_sent TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_subs_active ON subs(active);
            """
        )


def cleanup_events():
    cutoff = int(time.time() * 1000) - 45 * 86400 * 1000
    with closing(db()) as conn, conn:
        conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
    with closing(db()) as conn:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")


def backup_db():
    bdir = os.path.join(DATA_DIR, "backups")
    os.makedirs(bdir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    dest = os.path.join(bdir, f"mutant-{stamp}.db")
    with closing(db()) as src, closing(sqlite3.connect(dest)) as dst:
        src.backup(dst)
    files = sorted(glob(os.path.join(bdir, "mutant-*.db")))
    for old in files[:-7]:
        try:
            os.remove(old)
        except OSError:
            pass


def maintenance_loop():
    while True:
        time.sleep(6 * 3600)
        try:
            cleanup_events()
            backup_db()
        except Exception:
            traceback.print_exc()


class RateLimiter:
    def __init__(self):
        self.lock = threading.Lock()
        self.hits = {}

    def allow(self, key, limit, window):
        now = time.monotonic()
        with self.lock:
            q = self.hits.get(key)
            if q is None:
                q = deque()
                self.hits[key] = q
            while q and now - q[0] > window:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            if len(self.hits) > 5000:
                for k in list(self.hits)[:1000]:
                    if not self.hits[k]:
                        del self.hits[k]
            return True


limiter = RateLimiter()


def clean_text(value, limit):
    s = CONTROL_RE.sub("", str(value or ""))
    s = " ".join(s.split())
    return s[:limit]


def valid_day(value, past_days=3, future_days=1):
    if not isinstance(value, str) or not DAY_RE.match(value):
        return None
    try:
        d = date.fromisoformat(value)
    except ValueError:
        return None
    today = datetime.now(timezone.utc).date()
    if d < today - timedelta(days=past_days) or d > today + timedelta(days=future_days):
        return None
    return d.isoformat()


def read_day(value):
    if not isinstance(value, str) or not DAY_RE.match(value):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def verify_init_data(raw):
    """Returns (telegram_user_or_None, verified_bool)."""
    if not BOT_TOKEN or not isinstance(raw, str) or not raw or len(raw) > 8192:
        return None, False
    try:
        pairs = urllib.parse.parse_qsl(raw, keep_blank_values=True, strict_parsing=False)
        vals = {}
        for k, v in pairs:
            vals.setdefault(k, v)
        received = vals.pop("hash", "")
        if not received:
            return None, False
        check = "\n".join(f"{k}={vals[k]}" for k in sorted(vals))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received):
            return None, False
        try:
            auth_date = int(vals.get("auth_date", "0"))
        except ValueError:
            return None, False
        if abs(time.time() - auth_date) > 86400:
            return None, False
        user = json.loads(vals.get("user", "null"))
        if not isinstance(user, dict) or not user.get("id"):
            return None, False
        return user, True
    except Exception:
        return None, False


def sanitize_name(raw, fallback="Игрок"):
    s = clean_text(raw, 40)
    s = re.sub(r"<[^>]{0,40}>", "", s)
    s = s.replace("<", "").replace(">", "").replace("&", "")
    s = clean_text(s, 20)
    return s or fallback


def msk_today():
    return (datetime.now(timezone.utc) + timedelta(hours=3)).date().isoformat()


def period_range(period, anchor):
    if period == "all":
        return None, None
    if period == "week":
        return (date.fromisoformat(anchor) - timedelta(days=6)).isoformat(), anchor
    return anchor, anchor


def board_top(conn, mode, period, anchor, limit):
    start, end = period_range(period, anchor)
    where = "mode=?"
    params = [mode]
    if period != "all":
        where += " AND day>=? AND day<=?"
        params += [start, end]
    sql = f"""
        WITH best AS (
            SELECT player_key, name, score, ts, verified,
                   ROW_NUMBER() OVER (
                       PARTITION BY player_key ORDER BY score DESC, ts ASC
                   ) AS rn
            FROM scores WHERE {where}
        ), board AS (
            SELECT name, score, verified,
                   ROW_NUMBER() OVER (ORDER BY score DESC, ts ASC) AS rank_no
            FROM best WHERE rn=1
        )
        SELECT name, score, verified, rank_no FROM board ORDER BY rank_no LIMIT ?
    """
    return conn.execute(sql, (*params, limit)).fetchall()


def plural_ru(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def tg_top_text():
    today = msk_today()
    start, _ = period_range("week", today)
    with closing(db()) as conn:
        day_rows = board_top(conn, "classic", "day", today, 5)
        week_rows = board_top(conn, "classic", "week", today, 3)
        daily_rows = board_top(conn, "daily", "day", today, 3)
        week_total = conn.execute(
            "SELECT COUNT(DISTINCT player_key) FROM scores "
            "WHERE mode='classic' AND day>=? AND day<=?",
            (start, today),
        ).fetchone()[0]

    def line(i, row):
        mark = " ✓" if row["verified"] else ""
        return f"{i}. {row['name']}{mark} — <b>{row['score']}</b>"

    parts = ["🏆 <b>Топ классики · сегодня</b>"]
    if day_rows:
        parts += [line(r["rank_no"], r) for r in day_rows]
    else:
        parts.append("Пока пусто — займи первое место.")
    if daily_rows:
        parts.append("\n📅 <b>Челлендж дня</b>")
        parts += [line(r["rank_no"], r) for r in daily_rows]
    if week_rows:
        parts.append(
            f"\n🔥 <b>За 7 дней</b> · {week_total} "
            + plural_ru(week_total, "игрок", "игрока", "игроков")
        )
        parts += [line(r["rank_no"], r) for r in week_rows]
    parts.append("\nПолный топ: день / 7 дней / всё время — в игре.")
    return "\n".join(parts)


def personal_place(conn, player_key, mode, start=None, end=None):
    where = "mode=?"
    params = [mode]
    if start and end:
        where += " AND day>=? AND day<=?"
        params += [start, end]
    rows = conn.execute(
        f"""
        WITH best AS (
            SELECT player_key, score, ts,
                   ROW_NUMBER() OVER (
                       PARTITION BY player_key ORDER BY score DESC, ts ASC
                   ) AS rn
            FROM scores WHERE {where}
        )
        SELECT player_key, score, ts FROM best WHERE rn=1
        ORDER BY score DESC, ts ASC
        """,
        params,
    ).fetchall()
    for i, row in enumerate(rows, 1):
        if row["player_key"] == player_key:
            return {"rank": i, "score": row["score"], "total": len(rows)}
    return None


def tg_me_text(user_id):
    player_key = "tg:" + str(int(user_id))
    today = msk_today()
    week_start = (date.fromisoformat(today) - timedelta(days=6)).isoformat()
    with closing(db()) as conn:
        day_classic = personal_place(conn, player_key, "classic", today, today)
        day_daily = personal_place(conn, player_key, "daily", today, today)
        week = personal_place(conn, player_key, "classic", week_start, today)
        alltime = personal_place(conn, player_key, "classic")

    if not any((day_classic, day_daily, week, alltime)):
        return (
            "🧬 <b>Твой профиль</b>\n\n"
            "Пока нет результатов. Сыграй челлендж дня — и здесь появятся "
            "твой счёт и место в топе."
        )

    def fmt(label, row):
        if not row:
            return f"• {label}: —"
        return f"• {label}: <b>{row['score']}</b> · #{row['rank']} из {row['total']}"

    lines = [
        "🧬 <b>Твой профиль</b>",
        "",
        "<b>Сегодня</b>",
        fmt("классика", day_classic),
        fmt("челлендж", day_daily),
        "",
        fmt("7 дней", week),
        fmt("всё время", alltime),
    ]
    if alltime and alltime["rank"] == 1:
        lines.append("\n👑 Ты первый в общем топе. Держи поле.")
    lines.append("\n/start — сыграть · /top — весь топ")
    return "\n".join(lines)


def log_bot_event(ev, props=None):
    try:
        payload = json.dumps(props or {}, ensure_ascii=False, separators=(",", ":"))[:2000]
        with closing(db()) as conn, conn:
            conn.execute(
                "INSERT INTO events (ev, props, ip_hash, ts) VALUES (?,?,?,?)",
                (ev, payload, "", int(time.time() * 1000)),
            )
    except Exception:
        traceback.print_exc()


_OVERTAKE_LAST = {}
_OVERTAKE_LOCK = threading.Lock()


def notify_overtaken(day, mode, beater_key, beater_name, new_score, prev_score):
    """Ping players the beater just passed, so they come back for a rematch.

    Runs in a background thread: a score submit must never wait on the Bot API.
    Only Telegram-verified players who did not mute the bot get a message, at
    most once an hour per player and never more than three per submit.
    """
    if not BOT_TOKEN or new_score < 50:
        return
    try:
        with closing(db()) as conn:
            rows = conn.execute(
                "SELECT player_key, name, score FROM scores "
                "WHERE day=? AND mode=? AND score>? AND score<? AND player_key<>? "
                "ORDER BY score DESC LIMIT 8",
                (day, mode, prev_score, new_score, beater_key),
            ).fetchall()
            targets = []
            now = time.time()
            with _OVERTAKE_LOCK:
                if len(_OVERTAKE_LAST) > 5000:
                    _OVERTAKE_LAST.clear()
                for row in rows:
                    key = row["player_key"]
                    if not key.startswith("tg:"):
                        continue
                    try:
                        uid = int(key[3:])
                    except ValueError:
                        continue
                    if _OVERTAKE_LAST.get((uid, day), 0) > now - 3600:
                        continue
                    sub = conn.execute(
                        "SELECT chat_id, name FROM subs WHERE user_id=? AND active=1",
                        (uid,),
                    ).fetchone()
                    if not sub:
                        continue
                    _OVERTAKE_LAST[(uid, day)] = now
                    targets.append(
                        (sub["chat_id"], sub["name"] or row["name"], row["score"])
                    )
                    if len(targets) >= 3:
                        break
    except Exception:
        traceback.print_exc()
        return
    if not targets:
        return
    label = "челлендже дня" if mode == "daily" else "классике"

    def worker():
        for chat_id, their_name, their_score in targets:
            text = (
                f"⚡ <b>{beater_name}</b> обогнал(а) тебя в {label}: "
                f"<b>{new_score}</b> против твоих {their_score}.\n\n"
                "Поле то же, что и час назад. Верни своё место."
            )
            ok = tg_send("sendMessage", {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "reply_markup": {"inline_keyboard": [[
                    {"text": "🎮 Реванш", "url": GAME_LINK},
                    {"text": "🌍 Топ", "url": GAME_LINK + "?startapp=top"},
                ]]},
            })
            log_bot_event(
                "overtake_sent",
                {"ok": bool(ok), "mode": mode, "score": new_score},
            )

    threading.Thread(target=worker, daemon=True).start()


_CHALLENGE_LAST = {}
_CHALLENGE_LOCK = threading.Lock()


def notify_challenge_accepted(challenger_id, player_name, score, target):
    """Tell the challenger that their link was opened and played.

    Without this the challenge is one-way: the friend sees your score, but you
    never learn they accepted, so you never come back. One ping per challenger
    per hour, Telegram-verified players only, sent off the request thread.
    """
    if not BOT_TOKEN or challenger_id <= 0 or target <= 0 or score < 20:
        return
    now = time.time()
    with _CHALLENGE_LOCK:
        if len(_CHALLENGE_LAST) > 5000:
            _CHALLENGE_LAST.clear()
        if _CHALLENGE_LAST.get(challenger_id, 0) > now - 3600:
            return
        _CHALLENGE_LAST[challenger_id] = now
    try:
        with closing(db()) as conn:
            sub = conn.execute(
                "SELECT chat_id FROM subs WHERE user_id=? AND active=1",
                (challenger_id,),
            ).fetchone()
    except Exception:
        traceback.print_exc()
        return
    if not sub:
        return
    beat = bool(target) and score > target
    if beat:
        text = (
            f"🎯 <b>{player_name}</b> принял твой вызов и обошёл тебя: "
            f"<b>{score}</b> против {target}.\n\nТвой ход."
        )
    else:
        text = f"🎯 <b>{player_name}</b> принял твой вызов: <b>{score}</b>."
        text += (
            f"\n\nТвой счёт {target} держится." if target else "\n\nЗаходи проверить топ."
        )

    def worker():
        ok = tg_send("sendMessage", {
            "chat_id": sub["chat_id"],
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": {"inline_keyboard": [[
                {"text": "🎮 Ответить", "url": GAME_LINK},
                {"text": "🌍 Топ", "url": GAME_LINK + "?startapp=top"},
            ]]},
        })
        log_bot_event("challenge_ping", {"ok": bool(ok), "beat": beat, "score": score})

    threading.Thread(target=worker, daemon=True).start()


def tg_send(method, payload):
    """Best-effort call to the Telegram Bot API. Never blocks the request for long."""
    if not BOT_TOKEN:
        return False
    url = "https://api.telegram.org/bot" + BOT_TOKEN + "/" + method
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def tg_reply(chat_id, text, buttons=None):
    if buttons is None:
        buttons = [[{"text": "🎮 Играть", "url": GAME_LINK}]]
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {"inline_keyboard": buttons},
    }
    threading.Thread(target=tg_send, args=("sendMessage", payload), daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    server_version = "MutantAPI/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ---------- helpers ----------
    def cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None, "bad length"
        if length <= 0 or length > MAX_BODY:
            return None, "bad body size"
        raw = self.rfile.read(length)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            return None, "bad json"
        if not isinstance(obj, dict):
            return None, "bad payload"
        return obj, None

    def client_ip(self):
        peer = self.client_address[0]
        if peer in ("127.0.0.1", "::1"):
            real = clean_text(self.headers.get("X-Real-IP", ""), 64)
            if real:
                return real
        return peer

    def ip_hash(self):
        return hashlib.sha256(self.client_ip().encode()).hexdigest()[:16]

    def allowed(self, bucket, limit, window):
        return limiter.allow(bucket + ":" + self.client_ip(), limit, window)

    # ---------- routes ----------
    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/api/health":
                return self.health()
            if path == "/api/top":
                return self.top(qs)
            return self.send_json(404, {"error": "not found"})
        except Exception:
            traceback.print_exc()
            return self.send_json(500, {"error": "server error"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/api/score":
                return self.score()
            if path == "/api/name":
                return self.rename()
            if path == "/api/event":
                return self.event()
            if path == "/api/tg":
                return self.telegram_webhook()
            return self.send_json(404, {"error": "not found"})
        except Exception:
            traceback.print_exc()
            return self.send_json(500, {"error": "server error"})

    def health(self):
        with closing(db()) as conn, conn:
            scores = conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0]
            events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            subs = conn.execute("SELECT COUNT(*) FROM subs WHERE active=1").fetchone()[0]
        return self.send_json(200, {
            "ok": True,
            "version": "1.0",
            "scores": scores,
            "events": events,
            "subs": subs,
            "verified_scores": bool(BOT_TOKEN),
            "ts": int(time.time()),
        })

    def top(self, qs):
        mode = (qs.get("mode", ["classic"])[0] or "classic").lower()
        if mode not in ("classic", "daily"):
            return self.send_json(400, {"error": "bad mode"})
        period = (qs.get("period", ["day"])[0] or "day").lower()
        if period not in ("day", "week", "all"):
            return self.send_json(400, {"error": "bad period"})
        today = msk_today()
        anchor = read_day(qs.get("day", [""])[0]) or today
        start = end = anchor
        if period == "week":
            end = anchor
            start = (date.fromisoformat(end) - timedelta(days=6)).isoformat()
        elif period == "all":
            start = end = None

        try:
            limit = max(1, min(50, int(qs.get("limit", ["20"])[0])))
        except ValueError:
            limit = 20
        pid = clean_text(qs.get("pid", [""])[0], 64)
        if pid and not CLIENT_RE.match(pid):
            pid = ""

        where = "mode=?"
        params = [mode]
        if period != "all":
            where += " AND day>=? AND day<=?"
            params += [start, end]

        board_sql = f"""
            WITH best AS (
                SELECT player_key, client_id, name, score, apples, mutations, ts, verified,
                       ROW_NUMBER() OVER (
                           PARTITION BY player_key ORDER BY score DESC, ts ASC
                       ) AS rn
                FROM scores WHERE {where}
            ), board AS (
                SELECT *, ROW_NUMBER() OVER (ORDER BY score DESC, ts ASC) AS rank_no
                FROM best WHERE rn=1
            )
        """

        with closing(db()) as conn, conn:
            total = conn.execute(
                f"SELECT COUNT(DISTINCT player_key) FROM scores WHERE {where}", params
            ).fetchone()[0]
            rows = conn.execute(
                board_sql + " SELECT name, score, apples, mutations, verified, rank_no "
                "FROM board ORDER BY rank_no LIMIT ?",
                (*params, limit),
            ).fetchall()
            me = None
            if pid:
                me_row = conn.execute(
                    board_sql + " SELECT name, score, verified, rank_no "
                    "FROM board WHERE client_id=? ORDER BY rank_no LIMIT 1",
                    (*params, pid),
                ).fetchone()
                if me_row:
                    me = {
                        "name": me_row["name"],
                        "score": me_row["score"],
                        "rank": me_row["rank_no"],
                        "verified": bool(me_row["verified"]),
                    }

        entries = [
            {
                "rank": r["rank_no"],
                "name": r["name"],
                "score": r["score"],
                "apples": r["apples"],
                "mutations": r["mutations"],
                "verified": bool(r["verified"]),
            }
            for r in rows
        ]
        return self.send_json(200, {
            "day": anchor,
            "period": period,
            "from": start,
            "to": end,
            "mode": mode,
            "total": total,
            "entries": entries,
            "me": me,
        })

    def score(self):
        if not self.allowed("score-ip", 80, 3600):
            return self.send_json(429, {"error": "too many requests"})
        body, err = self.read_json()
        if err:
            return self.send_json(400, {"error": err})

        mode = str(body.get("mode", "classic")).lower()
        if mode not in ("classic", "daily"):
            return self.send_json(400, {"error": "bad mode"})
        day = valid_day(body.get("day"))
        if not day:
            return self.send_json(400, {"error": "bad day"})

        try:
            score = int(body.get("score"))
            apples = int(body.get("apples"))
            mutations = int(body.get("mutations"))
            duration = int(body.get("duration"))
        except (TypeError, ValueError):
            return self.send_json(400, {"error": "bad numbers"})

        try:
            challenger = int(body.get("challenger") or 0)
            challenge_target = int(body.get("challengeTarget") or 0)
        except (TypeError, ValueError):
            challenger = challenge_target = 0
        if not (0 <= challenger <= 10**12):
            challenger = 0
        if not (0 <= challenge_target <= 999999):
            challenge_target = 0

        if not (SCORE_MIN <= score <= SCORE_MAX):
            return self.send_json(422, {"error": "score out of range"})
        if not (0 <= apples <= 5000) or not (0 <= mutations <= 5000):
            return self.send_json(422, {"error": "stats out of range"})
        if not (1 <= duration <= DURATION_MAX):
            return self.send_json(422, {"error": "duration out of range"})

        # Every apple is worth 10..60 points and adds one mutation.
        if apples < 1 or score < apples * 10 or score > apples * 60:
            return self.send_json(422, {"error": "implausible score"})
        if abs(mutations - apples) > 2:
            return self.send_json(422, {"error": "implausible mutations"})
        if apples > duration * 12 + 5:
            return self.send_json(422, {"error": "implausible pace"})

        client_id = clean_text(body.get("clientId", ""), 64)
        if not CLIENT_RE.match(client_id):
            return self.send_json(400, {"error": "bad clientId"})
        if not self.allowed("score-client:" + client_id, 30, 3600):
            return self.send_json(429, {"error": "too many requests"})

        user, verified = verify_init_data(body.get("initData", ""))
        anon_key = "anon:" + hashlib.sha256(client_id.encode()).hexdigest()[:32]
        if verified and user:
            player_key = "tg:" + str(user.get("id"))
            fallback_name = clean_text(user.get("first_name", ""), 20) or "Игрок"
        else:
            player_key = anon_key
            fallback_name = "Игрок"
        name = sanitize_name(body.get("name"), fallback_name)

        now_ms = int(time.time() * 1000)
        with db_lock, closing(db()) as conn, conn:
            # First verified submit: carry the whole anonymous history (all days and
            # modes) into the Telegram identity, otherwise week/all-time boards split
            # the same player into two rows.
            if verified and user and player_key != anon_key:
                anon_rows = conn.execute(
                    "SELECT id, day, mode, score, apples, mutations, duration, ts "
                    "FROM scores WHERE player_key=?",
                    (anon_key,),
                ).fetchall()
                for anon_row in anon_rows:
                    tg_row = conn.execute(
                        "SELECT id, score, ts FROM scores "
                        "WHERE day=? AND mode=? AND player_key=?",
                        (anon_row["day"], anon_row["mode"], player_key),
                    ).fetchone()
                    if not tg_row:
                        conn.execute(
                            "UPDATE scores SET player_key=?, name=?, verified=1, client_id=? WHERE id=?",
                            (player_key, name, client_id, anon_row["id"]),
                        )
                    else:
                        if anon_row["score"] > tg_row["score"] or (
                            anon_row["score"] == tg_row["score"] and anon_row["ts"] < tg_row["ts"]
                        ):
                            conn.execute(
                                "UPDATE scores SET name=?, score=?, apples=?, mutations=?, "
                                "duration=?, ts=?, verified=1, client_id=? WHERE id=?",
                                (
                                    name,
                                    anon_row["score"],
                                    anon_row["apples"],
                                    anon_row["mutations"],
                                    anon_row["duration"],
                                    anon_row["ts"],
                                    client_id,
                                    tg_row["id"],
                                ),
                            )
                        conn.execute("DELETE FROM scores WHERE id=?", (anon_row["id"],))
            row = conn.execute(
                "SELECT score FROM scores WHERE day=? AND mode=? AND player_key=?",
                (day, mode, player_key),
            ).fetchone()
            prev_score = row["score"] if row else 0
            improved = row is None or score > row["score"]
            if improved:
                conn.execute(
                    """
                    INSERT INTO scores
                        (day, mode, player_key, client_id, name, score, apples,
                         mutations, duration, verified, ts)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(day, mode, player_key) DO UPDATE SET
                        client_id=excluded.client_id,
                        name=excluded.name,
                        score=excluded.score,
                        apples=excluded.apples,
                        mutations=excluded.mutations,
                        duration=excluded.duration,
                        verified=excluded.verified,
                        ts=excluded.ts
                    """,
                    (day, mode, player_key, client_id, name, score, apples,
                     mutations, duration, 1 if verified else 0, now_ms),
                )
            if verified and user:
                # The same Telegram player can use several devices. Point the whole
                # history at the latest device so "me" works on day/week/all boards,
                # even when the best row came from an older phone.
                conn.execute(
                    "UPDATE scores SET client_id=?, name=?, verified=1 WHERE player_key=?",
                    (client_id, name, player_key),
                )
            best_row = conn.execute(
                "SELECT score, ts FROM scores WHERE day=? AND mode=? AND player_key=?",
                (day, mode, player_key),
            ).fetchone()
            best_score = best_row["score"]
            best_ts = best_row["ts"]
            better = conn.execute(
                """
                SELECT COUNT(*) FROM scores
                WHERE day=? AND mode=? AND (score>? OR (score=? AND ts<?))
                """,
                (day, mode, best_score, best_score, best_ts),
            ).fetchone()[0]
            total = conn.execute(
                "SELECT COUNT(*) FROM scores WHERE day=? AND mode=?", (day, mode)
            ).fetchone()[0]
            leader = conn.execute(
                "SELECT MAX(score) FROM scores WHERE day=? AND mode=?", (day, mode)
            ).fetchone()[0] or 0

        if improved and verified and best_score == score and score > prev_score:
            notify_overtaken(day, mode, player_key, name, score, prev_score)
        if verified and user and challenger and challenger != user.get("id"):
            notify_challenge_accepted(challenger, name, score, challenge_target)

        return self.send_json(200, {
            "ok": True,
            "improved": bool(improved),
            "best": best_score,
            "rank": better + 1,
            "total": total,
            "leader": leader,
            "gap": max(0, leader - score),
            "verified": bool(verified),
        })

    def rename(self):
        if not self.allowed("name-ip", 80, 3600):
            return self.send_json(429, {"error": "too many requests"})
        body, err = self.read_json()
        if err:
            return self.send_json(400, {"error": err})
        day = valid_day(body.get("day"))
        if not day:
            return self.send_json(400, {"error": "bad day"})
        client_id = clean_text(body.get("clientId", ""), 64)
        if not CLIENT_RE.match(client_id):
            return self.send_json(400, {"error": "bad clientId"})
        user, verified = verify_init_data(body.get("initData", ""))
        fallback = "Игрок"
        if verified and user:
            fallback = clean_text(user.get("first_name", ""), 20) or fallback
        name = sanitize_name(body.get("name"), fallback)
        with db_lock, closing(db()) as conn, conn:
            # Rename the whole history for this identity so week/all-time boards stay consistent.
            if verified and user:
                player_key = "tg:" + str(user.get("id"))
                cur = conn.execute(
                    "UPDATE scores SET name=? WHERE player_key=? OR client_id=?",
                    (name, player_key, client_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE scores SET name=? WHERE client_id=?",
                    (name, client_id),
                )
        return self.send_json(200, {"ok": True, "updated": cur.rowcount})

    def telegram_webhook(self):
        if not BOT_TOKEN or not WEBHOOK_SECRET:
            return self.send_json(404, {"error": "not found"})
        got = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "") or ""
        if not hmac.compare_digest(got, WEBHOOK_SECRET):
            return self.send_json(403, {"error": "forbidden"})
        body, err = self.read_json()
        if err:
            # Acknowledge weird updates instead of making Telegram retry forever.
            return self.send_json(200, {"ok": True})
        msg = body.get("message")
        if not isinstance(msg, dict):
            return self.send_json(200, {"ok": True})
        chat = msg.get("chat")
        if not isinstance(chat, dict) or chat.get("type") != "private":
            return self.send_json(200, {"ok": True})
        chat_id = chat.get("id")
        text = msg.get("text")
        if not chat_id or not isinstance(text, str):
            return self.send_json(200, {"ok": True})
        frm = msg.get("from")
        user_id = frm.get("id") if isinstance(frm, dict) else None
        if not isinstance(user_id, int):
            user_id = None
        parts = text.strip().split()
        cmd = parts[0].split("@", 1)[0].lower() if parts else ""
        payload = parts[1].lower() if len(parts) > 1 else ""
        if cmd in ("/start", "/play", "/game"):
            if user_id:
                name = sanitize_name(
                    (frm.get("first_name") or "") + " " + (frm.get("last_name") or ""),
                    sanitize_name(frm.get("username") or "", "Игрок"),
                )
                with db_lock, closing(db()) as conn, conn:
                    conn.execute(
                        "INSERT INTO subs(user_id, chat_id, name, active, created_ts, last_sent) "
                        "VALUES(?,?,?,1,?,'') "
                        "ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id, "
                        "name=excluded.name, active=1",
                        (user_id, chat_id, name, int(time.time())),
                    )
            tg_reply(chat_id, TG_REMIND_ON if payload == "remind" else TG_WELCOME)
            log_bot_event("bot_start", {"remind": payload == "remind"})
        elif cmd in ("/stop", "/unsubscribe"):
            if user_id:
                with db_lock, closing(db()) as conn, conn:
                    conn.execute("UPDATE subs SET active=0 WHERE user_id=?", (user_id,))
            tg_reply(chat_id, TG_NO_REMIND)
            log_bot_event("bot_stop")
        elif cmd in ("/help", "/rules"):
            tg_reply(chat_id, TG_HELP)
            log_bot_event("bot_help")
        elif cmd in ("/top", "/rating"):
            try:
                text = tg_top_text()
            except Exception:
                traceback.print_exc()
                text = TG_TOP_HINT
            tg_reply(chat_id, text, [[
                {"text": "🌍 Открыть топ", "url": GAME_LINK + "?startapp=top"},
                {"text": "🎮 Играть", "url": GAME_LINK},
            ]])
            log_bot_event("bot_top")
        elif cmd in ("/me", "/profile", "/я"):
            try:
                text = tg_me_text(user_id) if user_id else TG_TOP_HINT
            except Exception:
                traceback.print_exc()
                text = TG_TOP_HINT
            tg_reply(chat_id, text, [[
                {"text": "🎮 Играть", "url": GAME_LINK},
                {"text": "🌍 Топ", "url": GAME_LINK + "?startapp=top"},
            ]])
            log_bot_event("bot_me")
        return self.send_json(200, {"ok": True})

    def event(self):
        if not self.allowed("event-ip", 180, 60) or not self.allowed("event-ip-hour", 1200, 3600):
            return self.send_json(429, {"error": "too many requests"})
        body, err = self.read_json()
        if err:
            return self.send_json(400, {"error": err})
        ev = clean_text(body.get("ev"), 40)
        if not EVENT_RE.match(ev):
            return self.send_json(400, {"error": "bad event"})
        props = body.get("props")
        if not isinstance(props, dict):
            props = {}
        try:
            props_json = json.dumps(props, ensure_ascii=False, separators=(",", ":"))[:2000]
        except Exception:
            props_json = "{}"
        with closing(db()) as conn, conn:
            conn.execute(
                "INSERT INTO events (ev, props, ip_hash, ts) VALUES (?,?,?,?)",
                (ev, props_json, self.ip_hash(), int(time.time() * 1000)),
            )
        return self.send_json(200, {"ok": True})


def main():
    init_db()
    cleanup_events()
    backup_db()
    threading.Thread(target=maintenance_loop, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.daemon_threads = True
    print(f"mutant-api listening on 127.0.0.1:{PORT}, db={DB_PATH}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

