#!/usr/bin/env python3
"""Configure the MUTANT bot via the Telegram Bot API.

Usage (token from env or /etc/mutant-api.env):
    sudo -u mutant python3 /opt/mutant-api/bot_setup.py
    TELEGRAM_BOT_TOKEN=123:ABC python3 server/bot_setup.py

Sets the short description, description, persistent menu button and the
/start webhook. Safe to rerun.
"""

import hashlib
import json
import os
import sys
import urllib.request
import uuid

API = "https://api.telegram.org/bot{token}/{method}"
GAME_URL = "https://flawden.github.io/mutant-mini-app/"
WEBHOOK_URL = "https://mutant-api.2-26-67-21.sslip.io/api/tg"
AVATAR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "avatar.jpg")
NAME = "МУТАНТ · змейка"
SHORT = "Змейка с мутациями: челлендж дня, топ игроков и вызовы друзьям."
DESC = (
    "МУТАНТ — змейка, которая мутирует. Каждое яблоко меняет правила: разгон, "
    "золотые яблоки, порталы и ещё несколько мутаций. Один челлендж дня для всех, "
    "глобальный топ, вызовы друзьям и достижения. Партия — 1–2 минуты, играть "
    "можно прямо в Telegram, без установки."
)


def load_token():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if token:
        return token
    paths = ["/etc/mutant-api.env", os.path.join(os.path.dirname(__file__), ".env")]
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("TELEGRAM_BOT_TOKEN="):
                        return line.split("=", 1)[1].strip()
        except OSError:
            continue
    sys.exit("TELEGRAM_BOT_TOKEN is not set")


def call(token, method, payload=None, timeout=20):
    url = API.format(token=token, method=method)
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return body


def call_multipart(token, method, fields, files, timeout=60):
    boundary = "----mutant" + uuid.uuid4().hex
    body = bytearray()
    for name, value in fields.items():
        body += (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n"
        ).encode("utf-8")
    for name, (filename, content, mime) in files.items():
        body += (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
            f'filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n'
        ).encode("utf-8")
        body += content + b"\r\n"
    body += f"--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        API.format(token=token, method=method),
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def main():
    token = load_token()
    me = call(token, "getMe")
    if not me.get("ok"):
        sys.exit("getMe failed: " + str(me.get("error") or me))
    bot = me.get("result", {})
    print(f"bot: @{bot.get('username')} · id {bot.get('id')}")

    calls = [
        ("setMyName", {"name": NAME}),
        ("setMyShortDescription", {"short_description": SHORT}),
        ("setMyDescription", {"description": DESC}),
        (
            "setMyCommands",
            {
                "commands": [
                    {"command": "start", "description": "Играть в МУТАНТ"},
                    {"command": "top", "description": "Текущий топ"},
                    {"command": "me", "description": "Мой счёт и место"},
                    {"command": "help", "description": "Правила и управление"},
                    {"command": "stop", "description": "Выключить напоминания"},
                ]
            },
        ),
        (
            "setChatMenuButton",
            {
                "menu_button": {
                    "type": "web_app",
                    "text": "Играть",
                    "web_app": {"url": GAME_URL},
                }
            },
        ),
    ]
    for method, payload in calls:
        res = call(token, method, payload)
        status = "ok" if res.get("ok") else "FAIL: " + str(res.get("description") or res.get("error"))
        print(f"{method}: {status}")

    if os.path.exists(AVATAR):
        with open(AVATAR, "rb") as fh:
            photo = fh.read()
        res = call_multipart(
            token,
            "setMyProfilePhoto",
            {"photo": json.dumps({"type": "static", "photo": "attach://avatar"})},
            {"avatar": ("avatar.jpg", photo, "image/jpeg")},
        )
        status = "ok" if res.get("ok") else "FAIL: " + str(res.get("description") or res.get("error"))
        print(f"setMyProfilePhoto: {status}")
    else:
        print("setMyProfilePhoto: skipped, avatar.jpg not found")

    secret = hashlib.sha256(("mutant-webhook:" + token).encode()).hexdigest()
    res = call(token, "setWebhook", {
        "url": WEBHOOK_URL,
        "secret_token": secret,
        "allowed_updates": ["message"],
    })
    status = "ok" if res.get("ok") else "FAIL: " + str(res.get("description") or res.get("error"))
    print(f"setWebhook: {status}")

    info = call(token, "getWebhookInfo")
    hook = info.get("result", {}) if info.get("ok") else {}
    print("webhook url:", hook.get("url") or "not set")
    print("pending updates:", hook.get("pending_update_count", 0))
    if hook.get("last_error_message"):
        print("last webhook error:", hook["last_error_message"])


if __name__ == "__main__":
    main()
