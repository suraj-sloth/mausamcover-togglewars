"""Abuse protection for a public demo: rate limits, the /ops password, webhook signatures, a Sarvam budget.

Everything is in memory (one process on a small box), so limits reset when the server restarts. That is fine for
a demo; the point is that nobody can burn the Sarvam credits or stuff fake events into the experiment.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import secrets
import threading
import time
from collections import defaultdict, deque

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from . import config

_lock = threading.Lock()
_hits: dict[str, deque] = defaultdict(deque)


def allow(key: str, limit: int, window_s: int) -> bool:
    """Sliding-window limit: at most `limit` hits per `window_s` seconds for `key`."""
    now = time.monotonic()
    with _lock:
        q = _hits[key]
        while q and now - q[0] > window_s:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True


def recent(key: str, window_s: int) -> int:
    """How many hits `key` had in the last `window_s` seconds (without adding one)."""
    now = time.monotonic()
    with _lock:
        q = _hits[key]
        while q and now - q[0] > window_s:
            q.popleft()
        return len(q)


def client_ip(request: Request) -> str:
    # Tailscale Funnel proxies from 127.0.0.1 and sets X-Forwarded-For; uvicorn --proxy-headers applies it.
    return request.client.host if request.client else "unknown"


def limit_ip(request: Request, bucket: str, limit: int, window_s: int):
    if not allow(f"{bucket}:{client_ip(request)}", limit, window_s):
        raise HTTPException(429, "Too many requests. Please wait a few minutes and try again.")


# ---------------------------------------------------------------- Sarvam daily budget

_budget = {"day": "", "used": 0}


def sarvam_spend() -> bool:
    """Count one Sarvam API call against today's cap (IST). False when the cap is reached."""
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date().isoformat()
    with _lock:
        if _budget["day"] != today:
            _budget.update(day=today, used=0)
        if _budget["used"] >= config.SARVAM_DAILY_CAP:
            return False
        _budget["used"] += 1
        return True


def sarvam_used() -> int:
    return _budget["used"]


# ---------------------------------------------------------------- /ops password (HTTP Basic)

_basic = HTTPBasic(realm="MausamCover ops")


def require_ops(request: Request, creds: HTTPBasicCredentials = Depends(_basic)):
    if not config.OPS_PASSWORD:
        raise HTTPException(503, "Set OPS_PASSWORD in .env to use /ops.")
    key = f"opsfail:{client_ip(request)}"
    if recent(key, 600) >= 10:  # 10 wrong passwords in 10 minutes -> locked out until they age out
        raise HTTPException(429, "Too many wrong passwords. Try again in 10 minutes.")
    ok = secrets.compare_digest(creds.username.encode(), b"ops") and \
        secrets.compare_digest(creds.password.encode(), config.OPS_PASSWORD.encode())
    if not ok:
        allow(key, 1_000_000, 600)  # record the failure
        raise HTTPException(401, "Wrong password", headers={"WWW-Authenticate": 'Basic realm="MausamCover ops"'})


# ---------------------------------------------------------------- Twilio webhook signature


def twilio_valid(url: str, params: dict, signature: str) -> bool:
    """X-Twilio-Signature = base64(HMAC-SHA1(auth token, url + sorted key/value pairs))."""
    if not config.TWILIO_AUTH_TOKEN or not signature:
        return False
    payload = url + "".join(k + str(params[k]) for k in sorted(params))
    digest = hmac.new(config.TWILIO_AUTH_TOKEN.encode(), payload.encode(), hashlib.sha1).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature)
