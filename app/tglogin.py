"""Log in with Telegram (the official Login Widget) for the rain markets.

Telegram signs the user's id/name with our bot token; we check that signature, then keep the person logged in with
our own signed cookie. The market identity is the same one the bot uses for that person (te-<sha256(chat id)>), so
one Telegram account = one market account = one free credit grant.

Setup (once): in @BotFather, /setdomain for the bot -> the site's domain (e.g. sloththin2.tail787363.ts.net).
https://core.telegram.org/widgets/login
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from . import config

COOKIE = "mc_tg"
MAX_AGE = 60 * 60 * 24 * 30
FIELDS = ("id", "first_name", "last_name", "username", "photo_url", "auth_date")


def enabled() -> bool:
    return bool(config.TELEGRAM_BOT_TOKEN)


def verify(params: dict) -> dict | None:
    """Check a Login Widget callback. -> {"id", "name"} or None if the signature or age is wrong."""
    got = params.get("hash", "")
    data = {k: v for k, v in params.items() if k in FIELDS}
    if not got or "id" not in data or "auth_date" not in data:
        return None
    check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    secret = hashlib.sha256(config.TELEGRAM_BOT_TOKEN.encode()).digest()
    want = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, got):
        return None
    if time.time() - int(data["auth_date"]) > 86400:  # Telegram's signed login is only good for a day
        return None
    name = data.get("username") and "@" + data["username"] or data.get("first_name", "Telegram user")
    return {"id": str(int(data["id"])), "name": name[:40]}


def _key() -> bytes:
    # A server-only secret derived from the bot token: anyone who can forge this can already run the bot.
    return hashlib.sha256(b"mausamcover-session:" + config.TELEGRAM_BOT_TOKEN.encode()).digest()


def make_cookie(user: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps({**user, "t": int(time.time())}).encode()).decode().rstrip("=")
    return body + "." + hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()


def read_cookie(value: str | None) -> dict | None:
    if not value or "." not in value or not enabled():
        return None
    body, sig = value.rsplit(".", 1)
    if not hmac.compare_digest(hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest(), sig):
        return None
    try:
        user = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except ValueError:
        return None
    if time.time() - user.get("t", 0) > MAX_AGE:
        return None
    return {"id": user["id"], "name": user["name"]}
