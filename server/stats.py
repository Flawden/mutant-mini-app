#!/usr/bin/env python3
"""MUTANT API report: funnel, boards and health for the last N days.

Run on the server (read-only):
    sudo -u mutant python3 /opt/mutant-api/stats.py 7
"""

import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

DATA_DIR = os.environ.get("DATA_DIR", "/var/lib/mutant-api")
DB_PATH = os.path.join(DATA_DIR, "mutant.db")
DAYS = 7


def open_db():
    if not os.path.exists(DB_PATH):
        sys.exit(f"database not found: {DB_PATH}")
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=8)
    conn.row_factory = sqlite3.Row
    return conn


def day_keys(days):
    today = datetime.now(timezone.utc).date()
    return [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]


def fmt_num(n):
    return f"{n:,}".replace(",", " ")


def section(title):
    print()
    print(title)
    print("-" * len(title))


def main():
    days = DAYS
    if len(sys.argv) > 1:
        try:
            days = max(1, min(90, int(sys.argv[1])))
        except ValueError:
            sys.exit("usage: stats.py [days]")

    keys = day_keys(days)
    since = keys[0]
    conn = open_db()

    print(f"МУТАНТ API · отчёт за {days} дн. · {keys[0]} .. {keys[-1]} (UTC)")
    print(f"база: {DB_PATH} · {fmt_num(os.path.getsize(DB_PATH))} байт")

    scores = conn.execute(
        "SELECT day, mode, name, score, apples, mutations, verified, ts "
        "FROM scores WHERE day >= ? ORDER BY day, score DESC",
        (since,),
    ).fetchall()
    events = conn.execute(
        "SELECT ev, props, ip_hash, ts FROM events WHERE ts >= ?",
        (int(datetime.fromisoformat(keys[0]).replace(tzinfo=timezone.utc).timestamp() * 1000),),
    ).fetchall()

    by_day = defaultdict(lambda: {"classic": 0, "daily": 0, "classic_best": 0, "daily_best": 0})
    verified = 0
    for row in scores:
        bucket = by_day[row["day"]]
        bucket[row["mode"]] += 1
        bucket[row["mode"] + "_best"] = max(bucket[row["mode"] + "_best"], row["score"])
        verified += 1 if row["verified"] else 0

    section("Игроки")
    print(f"{'день':<12}{'классика':>10}{'лучший':>9}{'челлендж':>11}{'лучший':>9}")
    for key in keys:
        b = by_day[key]
        print(f"{key:<12}{b['classic']:>10}{b['classic_best']:>9}{b['daily']:>11}{b['daily_best']:>9}")
    print(f"\nвсего записей: {fmt_num(len(scores))} · подтверждено Telegram: {verified}")

    ev_by_day = defaultdict(Counter)
    ev_total = Counter()
    sources = Counter()
    uniques = defaultdict(set)
    players = defaultdict(set)
    for row in events:
        day = datetime.fromtimestamp(row["ts"] / 1000, timezone.utc).date().isoformat()
        ev_by_day[day][row["ev"]] += 1
        ev_total[row["ev"]] += 1
        if row["ip_hash"]:
            uniques[day].add(row["ip_hash"])
        try:
            props = json.loads(row["props"])
        except (TypeError, ValueError):
            props = {}
        if not isinstance(props, dict):
            props = {}
        sp = props.get("sp")
        if row["ev"] == "open":
            sp = sp if isinstance(sp, str) else ""
            if not sp:
                sources["прямой вход"] += 1
            elif sp.startswith("cs"):
                sources["вызов"] += 1
            elif sp == "top":
                sources["топ"] += 1
            elif sp in ("remind", "start"):
                sources["напоминание"] += 1
            elif re.fullmatch(r"tt\d{1,3}", sp):
                sources[f"ролик {sp}"] += 1
            else:
                sources["другое"] += 1
        cid = props.get("cid")
        if isinstance(cid, str) and 8 <= len(cid) <= 64:
            players[day].add(cid)

    funnel = [
        ("open", "открыли"),
        ("start", "начали игру"),
        ("game_over", "доиграли"),
        ("share", "поделились"),
        ("challenge_open", "открыли вызов"),
        ("top_open", "открыли топ"),
        ("score_submit", "попали в топ"),
        ("name_set", "сменили имя"),
        ("share_story", "выложили сторис"),
        ("remind_open", "включили напоминание"),
        ("achievement", "получили ачивку"),
    ]

    section("Воронка за период")
    opens = ev_total.get("open", 0)
    starts = ev_total.get("start", 0)
    overs = ev_total.get("game_over", 0)
    shares = ev_total.get("share", 0)
    print(f"{'событие':<20}{'всего':>8}{'к open':>9}{'к start':>9}")
    for ev, label in funnel:
        n = ev_total.get(ev, 0)
        p_open = f"{n / opens * 100:.0f}%" if opens else "—"
        p_start = f"{n / starts * 100:.0f}%" if starts else "—"
        print(f"{label:<20}{n:>8}{p_open:>9}{p_start:>9}")
    print(f"\nоткрытия по дням: " + ", ".join(f"{k[-5:]}: {ev_by_day[k].get('open', 0)}" for k in keys))
    print("уник. IP по дням: " + ", ".join(f"{k[-5:]}: {len(uniques[k])}" for k in keys))
    print("уник. игроков:   " + ", ".join(f"{k[-5:]}: {len(players[k])}" for k in keys))
    d1 = []
    for i in range(len(keys) - 1):
        cur, nxt = keys[i], keys[i + 1]
        if players[cur]:
            kept = len(players[cur] & players[nxt])
            d1.append(f"{cur[-5:]}: {kept}/{len(players[cur])} ({kept / len(players[cur]) * 100:.0f}%)")
    if d1:
        print("вернулись на след. день: " + ", ".join(d1))
    if sources:
        total_src = sum(sources.values())
        print(
            "источники входов:   "
            + " · ".join(
                f"{label} {n} ({n / total_src * 100:.0f}%)"
                for label, n in sources.most_common()
            )
        )

    section("Бот")
    try:
        subs_active = conn.execute("SELECT COUNT(*) FROM subs WHERE active=1").fetchone()[0]
        subs_total = conn.execute("SELECT COUNT(*) FROM subs").fetchone()[0]
    except sqlite3.Error:
        subs_active = subs_total = 0
    reminders = 0
    for row in events:
        if row["ev"] != "reminder_sent":
            continue
        try:
            reminders += int(json.loads(row["props"]).get("sent", 0))
        except (TypeError, ValueError, AttributeError):
            pass
    print(f"подписчики: {subs_active} активных · {subs_total} всего")
    print(
        f"/start: {ev_total.get('bot_start', 0)} · "
        f"/top: {ev_total.get('bot_top', 0)} · "
        f"/me: {ev_total.get('bot_me', 0)} · "
        f"/stop: {ev_total.get('bot_stop', 0)}"
    )
    print(f"напоминаний отправлено: {reminders}")
    print(f"сообщений «тебя обогнали»: {ev_total.get('overtake_sent', 0)}")
    print(f"сообщений «вызов принят»: {ev_total.get('challenge_ping', 0)}")

    section("Последний день: топ")
    last = keys[-1]
    for mode, title in (("classic", "классика"), ("daily", "челлендж")):
        rows = [r for r in scores if r["day"] == last and r["mode"] == mode][:5]
        print(f"{title}: " + (", ".join(f"{r['name']} {r['score']}" for r in rows) if rows else "пусто"))

    daily_split = Counter()
    for row in events:
        if row["ev"] != "game_over":
            continue
        try:
            props = json.loads(row["props"])
        except (TypeError, ValueError):
            props = {}
        daily_split["daily" if props.get("daily") else "classic"] += 1
    section("Режимы")
    print(f"забеги: классика {daily_split['classic']} · челлендж {daily_split['daily']}")
    avg = conn.execute(
        "SELECT AVG(score), AVG(duration) FROM scores WHERE day >= ?", (since,)
    ).fetchone()
    if avg and avg[0]:
        print(f"средний результат: {avg[0]:.0f} за {avg[1]:.0f} сек")

    section("База")
    bdir = os.path.join(DATA_DIR, "backups")
    if os.path.isdir(bdir):
        backups = sorted(
            (os.path.getmtime(os.path.join(bdir, f)), f) for f in os.listdir(bdir) if f.endswith(".db")
        )
        if backups:
            ts, name = backups[-1]
            when = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
            print(f"бэкапов: {len(backups)} · последний {name} ({when})")
    else:
        print("бэкапов пока нет")
    print(f"событий в базе: {fmt_num(conn.execute('SELECT COUNT(*) FROM events').fetchone()[0])}")

    conn.close()


if __name__ == "__main__":
    main()
