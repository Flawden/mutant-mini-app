#!/usr/bin/env python3
"""Send the daily challenge reminder to everyone who started the MUTANT bot.

Runs from a systemd timer at 09:00 MSK (06:00 UTC). Sends at most one message
per Telegram user per MSK day, skips /stop subscribers and disables users who
blocked the bot. Stdlib only.

Usage:
    python3 notify.py            # real run
    python3 notify.py --dry-run  # print the message and counts, send nothing
    python3 notify.py --force    # ignore last_sent (manual re-send)
"""

import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

DATA_DIR = os.environ.get("DATA_DIR", "/var/lib/mutant-api")
DB_PATH = os.path.join(DATA_DIR, "mutant.db")
GAME_LINK = "https://t.me/MutantAppBot/mutant_game"
API = "https://api.telegram.org/bot{token}/{method}"
MAX_SEND = 900


def load_token():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if token:
        return token
    for path in ["/etc/mutant-api.env", os.path.join(os.path.dirname(__file__), ".env")]:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("TELEGRAM_BOT_TOKEN="):
                        return line.split("=", 1)[1].strip().strip("'\"")
        except OSError:
            continue
    sys.exit("TELEGRAM_BOT_TOKEN is not set")


def msk_today():
    return (datetime.now(timezone.utc) + timedelta(hours=3)).date().isoformat()


def db():
    conn = sqlite3.connect(DB_PATH, timeout=8)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=8000")
    return conn


def one_top(conn, mode, day):
    row = conn.execute(
        """
        WITH best AS (
            SELECT player_key, name, score, ts,
                   ROW_NUMBER() OVER (
                       PARTITION BY player_key ORDER BY score DESC, ts ASC
                   ) AS rn
            FROM scores WHERE mode=? AND day=?
        )
        SELECT name, score FROM best WHERE rn=1 ORDER BY score DESC, ts ASC LIMIT 1
        """,
        (mode, day),
    ).fetchone()
    return row


def player_day(conn, user_id, mode, day):
    key = "tg:" + str(int(user_id))
    rows = conn.execute(
        """
        WITH best AS (
            SELECT player_key, score, ts,
                   ROW_NUMBER() OVER (
                       PARTITION BY player_key ORDER BY score DESC, ts ASC
                   ) AS rn
            FROM scores WHERE mode=? AND day=?
        )
        SELECT player_key, score, ts FROM best WHERE rn=1
        ORDER BY score DESC, ts ASC
        """,
        (mode, day),
    ).fetchall()
    for i, row in enumerate(rows, 1):
        if row["player_key"] == key:
            return {"score": row["score"], "rank": i, "total": len(rows)}
    return None


def daily_streak(conn, user_id, today):
    """Consecutive daily-challenge days ending yesterday (today is not played yet)."""
    key = "tg:" + str(int(user_id))
    start = (date.fromisoformat(today) - timedelta(days=15)).isoformat()
    rows = conn.execute(
        "SELECT DISTINCT day FROM scores WHERE mode='daily' AND player_key=? "
        "AND day>=? AND day<? ORDER BY day DESC",
        (key, start, today),
    ).fetchall()
    days = {row["day"] for row in rows}
    streak = 0
    day = date.fromisoformat(today) - timedelta(days=1)
    while day.isoformat() in days:
        streak += 1
        day -= timedelta(days=1)
    return streak


def last_week_range(today):
    """Monday..Sunday of the week before the given MSK day."""
    d = date.fromisoformat(today)
    this_monday = d - timedelta(days=d.weekday())
    start = this_monday - timedelta(days=7)
    end = this_monday - timedelta(days=1)
    return start.isoformat(), end.isoformat()


def week_leaders(conn, start, end, limit=3):
    rows = conn.execute(
        """
        WITH best AS (
            SELECT player_key, name, score, ts,
                   ROW_NUMBER() OVER (
                       PARTITION BY player_key ORDER BY score DESC, ts ASC
                   ) AS rn
            FROM scores WHERE mode='classic' AND day>=? AND day<=?
        )
        SELECT name, score FROM best WHERE rn=1
        ORDER BY score DESC, ts ASC LIMIT ?
        """,
        (start, end, limit),
    ).fetchall()
    total = conn.execute(
        "SELECT COUNT(DISTINCT player_key) FROM scores "
        "WHERE mode='classic' AND day>=? AND day<=?",
        (start, end),
    ).fetchone()[0]
    return rows, total


def build_message(conn, today, user_id=None):
    now_top = one_top(conn, "classic", today)
    y = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    yesterday = one_top(conn, "daily", y)

    blocks = []
    if user_id:
        personal = []
        mine = player_day(conn, user_id, "daily", y)
        if mine:
            personal.append(
                f"Вчера в челлендже: <b>{mine['score']}</b> · "
                f"#{mine['rank']} из {mine['total']}."
            )
        else:
            classic = player_day(conn, user_id, "classic", y)
            if classic:
                personal.append(
                    f"Вчера в классике: <b>{classic['score']}</b> · "
                    f"#{classic['rank']} из {classic['total']}. Челлендж ещё ждёт."
                )
            else:
                personal.append("Вчера ты не играл — сегодня хороший день начать.")
        streak = daily_streak(conn, user_id, today)
        if streak >= 2:
            personal.append(f"🔥 Челлендж {streak} дн. подряд — не теряй серию.")
        blocks.append("\n".join(personal))
    if date.fromisoformat(today).weekday() == 0:
        start, end = last_week_range(today)
        leaders, total = week_leaders(conn, start, end)
        if leaders:
            week = ["🏁 <b>Итоги прошлой недели</b>"]
            week += [
                f"{i}. {row['name']} — <b>{row['score']}</b>"
                for i, row in enumerate(leaders, 1)
            ]
            if total > len(leaders):
                week.append(f"…и ещё {total - len(leaders)}")
            blocks.append("\n".join(week))
    tops = []
    if now_top:
        tops.append(f"🏆 Сейчас в классике: {now_top['name']} — <b>{now_top['score']}</b>")
    if yesterday:
        tops.append(f"🌙 Вчера в челлендже: {yesterday['name']} — {yesterday['score']}")
    if tops:
        blocks.append("\n".join(tops))
    blocks.append("Новое поле на сегодня — одинаковое для всех. Минута, и ты в топе.")
    return "🧬 <b>Челлендж дня уже ждёт</b>\n\n" + "\n\n".join(blocks)


def send(token, chat_id, text):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {
            "inline_keyboard": [[
                {"text": "🎮 Играть", "url": GAME_LINK},
                {"text": "🌍 Топ", "url": GAME_LINK + "?startapp=top"},
            ]]
        },
    }
    req = urllib.request.Request(
        API.format(token=token, method="sendMessage"),
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300, ""
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8", "replace"))
            desc = str(body.get("description") or "")
        except Exception:
            desc = ""
        return False, desc or f"http {exc.code}"
    except Exception as exc:
        return False, str(exc)


def main():
    dry = "--dry-run" in sys.argv
    force = "--force" in sys.argv
    token = "" if dry else load_token()
    today = msk_today()

    if not os.path.exists(DB_PATH):
        sys.exit(f"database not found: {DB_PATH}")

    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT user_id, chat_id, name, last_sent FROM subs "
            "WHERE active=1 ORDER BY created_ts LIMIT ?",
            (MAX_SEND,),
        ).fetchall()
        texts = {}
        for row in rows:
            try:
                texts[row["user_id"]] = build_message(conn, today, row["user_id"])
            except Exception as exc:
                print(f"message {row['user_id']}: {exc}", file=sys.stderr)
                texts[row["user_id"]] = build_message(conn, today)

    if dry:
        pending = [r for r in rows if force or r["last_sent"] != today]
        sample = pending[0] if pending else (rows[0] if rows else None)
        print(f"db: {DB_PATH}")
        print(f"day: {today} · subscribers: {len(rows)} · would send: {len(pending)}")
        print("--- message ---")
        print(texts.get(sample["user_id"], "") if sample else "")
        return

    sent = failed = skipped = blocked = 0
    for row in rows:
        if not force and row["last_sent"] == today:
            skipped += 1
            continue
        ok, desc = send(token, row["chat_id"], texts.get(row["user_id"], ""))
        if ok:
            with closing(db()) as conn, conn:
                conn.execute(
                    "UPDATE subs SET last_sent=? WHERE user_id=?",
                    (today, row["user_id"]),
                )
            sent += 1
        else:
            failed += 1
            low = desc.lower()
            if "blocked" in low or "chat not found" in low or "deactivated" in low:
                with closing(db()) as conn, conn:
                    conn.execute("UPDATE subs SET active=0 WHERE user_id=?", (row["user_id"],))
                blocked += 1
            print(f"fail {row['user_id']}: {desc}", file=sys.stderr)
        time.sleep(0.05)

    print(
        f"day {today}: sent {sent}, skipped {skipped}, "
        f"failed {failed} (blocked {blocked}), subscribers {len(rows)}"
    )
    if sent:
        try:
            with closing(db()) as conn, conn:
                conn.execute(
                    "INSERT INTO events (ev, props, ip_hash, ts) VALUES (?,?,?,?)",
                    (
                        "reminder_sent",
                        json.dumps(
                            {"sent": sent, "failed": failed, "subs": len(rows)},
                            separators=(",", ":"),
                        ),
                        "",
                        int(time.time() * 1000),
                    ),
                )
        except Exception as exc:
            print(f"event log failed: {exc}", file=sys.stderr)
    if failed and not sent:
        sys.exit(1)


if __name__ == "__main__":
    main()
