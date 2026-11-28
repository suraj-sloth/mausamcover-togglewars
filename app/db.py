import json
import sqlite3
import time
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS policies (
  id TEXT PRIMARY KEY, phone TEXT, language TEXT, quote_json TEXT, terms_hash TEXT,
  status TEXT,            -- quoted | accepted | active | settled
  pay_link TEXT, created_at REAL,
  identity TEXT,          -- Flagsmith identity (web-<uuid> / tg-<chat id>)
  style TEXT,             -- quote copy shown: control | story
  in_experiment INTEGER,  -- enrolled in the running experiment when shown?
  channel TEXT            -- web | telegram | whatsapp | sim
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, policy_id TEXT, kind TEXT, detail_json TEXT, at REAL
);
-- local mirror of on-chain market trades (for price charts and portfolios; the chain is the source of truth)
CREATE TABLE IF NOT EXISTS market_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT, market_id INTEGER, identity TEXT, yes INTEGER, buy INTEGER,
  credits REAL, shares REAL, yes_price REAL, tx TEXT, at REAL
);
"""


@contextmanager
def conn():
    c = sqlite3.connect(config.DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init():
    with conn() as c:
        c.executescript(SCHEMA)


def log_event(policy_id: str | None, kind: str, detail: dict):
    with conn() as c:
        c.execute("INSERT INTO events (policy_id, kind, detail_json, at) VALUES (?,?,?,?)",
                  (policy_id, kind, json.dumps(detail), time.time()))


def save_policy(pid: str, phone: str, language: str, quote: dict, terms_hash: str, status: str, pay_link: str,
                identity: str, style: str, in_experiment: bool, channel: str):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO policies VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (pid, phone, language, json.dumps(quote), terms_hash, status, pay_link, time.time(),
                   identity, style, int(in_experiment), channel))


def set_status(pid: str, status: str):
    with conn() as c:
        c.execute("UPDATE policies SET status=? WHERE id=?", (status, pid))


def get_policy(pid: str) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM policies WHERE id=?", (pid,)).fetchone()
    return _policy(r) if r else None


def latest_policy(identity: str) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM policies WHERE identity=? ORDER BY created_at DESC LIMIT 1",
                      (identity,)).fetchone()
    return _policy(r) if r else None


def list_policies(limit: int = 30) -> list[dict]:
    with conn() as c:
        return [_policy(r) for r in c.execute("SELECT * FROM policies WHERE channel != 'sim' "
                                              "ORDER BY created_at DESC LIMIT ?", (limit,))]


def events(pid: str | None = None, limit: int = 60) -> list[dict]:
    with conn() as c:
        q = "SELECT * FROM events " + ("WHERE policy_id=? " if pid else "") + "ORDER BY id DESC LIMIT ?"
        rows = c.execute(q, ((pid, limit) if pid else (limit,))).fetchall()
    return [{**dict(r), "detail": json.loads(r["detail_json"])} for r in rows]


def tally(include_sim: bool, since: float = 0.0) -> dict:
    """Local mirror of the experiment, per arm: people shown a quote, and how many of them converted.
    Counted per identity (first arm seen), like Flagsmith does. Flagsmith's results page is the source of truth.
    -> {"control": {...}, "story": {...}, "by_business": {business: {"control": {...}, "story": {...}}}}"""
    where = "WHERE p.created_at >= ?" + ("" if include_sim else " AND p.channel != 'sim'")
    sql = f"""
    WITH first AS (
      -- SQLite: bare columns come from the row holding MIN(created_at)
      SELECT identity, style, channel, COALESCE(json_extract(quote_json, '$.business'), 'mela') AS business,
             MIN(created_at) FROM policies p {where} GROUP BY identity
    ), conv AS (
      SELECT p.identity,
             MAX(e.kind = 'quote_accepted') AS accepted,
             MAX(e.kind = 'premium_paid') AS paid,
             MAX(e.kind = 'asked_clarification') AS asked
      FROM events e JOIN policies p ON p.id = e.policy_id WHERE p.created_at >= ? GROUP BY p.identity
    )
    SELECT f.business, f.style, COUNT(*) AS shown, COALESCE(SUM(c.accepted),0) AS accepted,
           COALESCE(SUM(c.paid),0) AS paid, COALESCE(SUM(c.asked),0) AS asked
    FROM first f LEFT JOIN conv c ON c.identity = f.identity GROUP BY f.business, f.style
    """
    with conn() as c:
        rows = [dict(r) for r in c.execute(sql, (since, since))]

    def arm(rs: list[dict]) -> dict:
        r = {k: sum(x[k] for x in rs) for k in ("shown", "accepted", "paid", "asked")}
        n = r["shown"]
        return {**r, "accept_rate": (r["accepted"] / n) if n else None,
                "paid_rate": (r["paid"] / n) if n else None, "ask_rate": (r["asked"] / n) if n else None}

    out = {s: arm([r for r in rows if r["style"] == s]) for s in ("control", "story")}
    out["by_business"] = {b: {s: arm([r for r in rows if r["style"] == s and r["business"] == b])
                              for s in ("control", "story")}
                          for b in sorted({r["business"] for r in rows})}
    return out


def _policy(r) -> dict:
    d = dict(r)
    d["quote"] = json.loads(d.pop("quote_json"))
    return d


def log_trade(market_id: int, identity: str, yes: bool, buy: bool, credits: float, shares: float, yes_price: float,
              tx: str):
    with conn() as c:
        c.execute("INSERT INTO market_trades (market_id, identity, yes, buy, credits, shares, yes_price, tx, at) "
                  "VALUES (?,?,?,?,?,?,?,?,?)", (market_id, identity, int(yes), int(buy), credits, shares, yes_price,
                                                 tx, time.time()))


def trades(market_id: int | None = None, identity: str | None = None, limit: int = 500) -> list[dict]:
    q, args = "SELECT * FROM market_trades WHERE 1=1", []
    if market_id is not None:
        q, args = q + " AND market_id=?", [*args, market_id]
    if identity is not None:
        q, args = q + " AND identity=?", [*args, identity]
    with conn() as c:
        return [dict(r) for r in c.execute(q + " ORDER BY at DESC LIMIT ?", (*args, limit))][::-1]


def market_identities(market_id: int) -> list[str]:
    with conn() as c:
        return [r[0] for r in c.execute("SELECT DISTINCT identity FROM market_trades WHERE market_id=?", (market_id,))]
