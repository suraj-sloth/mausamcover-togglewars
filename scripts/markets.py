"""Operator tasks for the play-money rain markets (contracts/MausamMarket.sol, Base Sepolia by default;
set CHAIN_NETWORK=hyperevm-testnet in .env for Hyperliquid's HyperEVM testnet).

  uv run python scripts/markets.py balance          # operator wallet + gas
  uv run python scripts/markets.py deploy           # deploy the contract, write contracts/deployments.json
  uv run python scripts/markets.py create           # open the default markets (skips ones that exist)
  uv run python scripts/markets.py status
  uv run python scripts/markets.py resolve          # resolve every market whose window has passed (Open-Meteo)
  uv run python scripts/markets.py resolve --dry-run

Each market's rule is stored in deployments.json (place, coordinates, time windows in IST, threshold), so anyone
can recompute the outcome: YES if the Open-Meteo hourly rainfall summed over ANY one window reaches the threshold.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402

from app import config, engine, market  # noqa: E402

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
LIQUIDITY = 5000  # credits seeded per market: deeper pool -> a 100-credit trade moves the price a few points


def _save(dep: dict):
    allp = json.loads(market.DEPLOYMENTS.read_text()) if market.DEPLOYMENTS.exists() else {}
    allp[config.CHAIN_NETWORK] = dep
    market.DEPLOYMENTS.write_text(json.dumps(allp, indent=2) + "\n")


def _w(day: dt.date, start_h: int, end_h: int) -> list[str]:
    s = dt.datetime.combine(day, dt.time(start_h), IST)
    return [s.isoformat(), (s + dt.timedelta(hours=end_h - start_h)).isoformat()]


def forecast_prob(lat: float, lon: float, windows: list[list[str]]) -> float | None:
    """Highest Open-Meteo hourly precipitation probability inside the windows (a rough starting price)."""
    try:
        r = httpx.get("https://api.open-meteo.com/v1/forecast", timeout=15, params={
            "latitude": lat, "longitude": lon, "hourly": "precipitation_probability", "timezone": "Asia/Kolkata",
            "forecast_days": 16})
        h = r.json()["hourly"]
        ps = [p for t, p in zip(h["time"], h["precipitation_probability"]) if p is not None and any(
            dt.datetime.fromisoformat(a).replace(tzinfo=None) < dt.datetime.fromisoformat(t) <=
            dt.datetime.fromisoformat(b).replace(tzinfo=None) for a, b in windows)]
        return max(ps) / 100 if ps else None
    except Exception as e:
        print("forecast failed:", e)
        return None


def default_markets() -> list[dict]:
    today = dt.datetime.now(IST).date()
    sat = today + dt.timedelta(days=(5 - today.weekday()) % 7 or 7)
    cs = engine.MELAS["commercial-street"]
    vv = engine.BUSINESSES["street"]["places"]["vv-puram"]
    kolar = engine.BUSINESSES["farm"]["places"]["kolar"]
    farm_days = [today + dt.timedelta(days=d) for d in range(2, 16)]
    farm_p = 1 - (1 - engine.BUSINESSES["farm"]["trigger_prob"]) ** len(farm_days)
    return [
        {"key": f"cs-{today}-noon", "place": cs["name"], "lat": cs["lat"], "lon": cs["lon"], "threshold_mm": 1.0,
         "windows": [_w(today, 12, 16)], "start": "forecast",
         "question": f"Will it rain (1 mm or more) at Commercial Street, Bengaluru, between 12 and 4 PM today, "
                     f"{today:%a %-d %b}?"},
        {"key": f"cs-{sat}-evening", "place": cs["name"], "lat": cs["lat"], "lon": cs["lon"],
         "threshold_mm": 15.0, "windows": [_w(sat, 16, 22)], "start": engine.BUSINESSES["mela"]["trigger_prob"],
         "question": f"Will 15 mm or more of rain fall at Commercial Street between 4 and 10 PM on {sat:%a %-d %b}?"},
        {"key": f"vv-{sat}-night", "place": vv["name"], "lat": vv["lat"], "lon": vv["lon"], "threshold_mm": 12.0,
         "windows": [_w(sat, 17, 23)], "start": engine.BUSINESSES["street"]["trigger_prob"],
         "question": f"Will 12 mm or more of rain fall at VV Puram Food Street between 5 and 11 PM on {sat:%a %-d %b}?"},
        {"key": f"kolar-{farm_days[0]}-harvest", "place": kolar["name"], "lat": kolar["lat"], "lon": kolar["lon"],
         "threshold_mm": 25.0, "windows": [_w(d, 6, 18) for d in farm_days], "start": round(farm_p, 3),
         "question": f"Will Kolar get 25 mm or more of rain on any one day (6 AM to 6 PM) between "
                     f"{farm_days[0]:%-d %b} and {farm_days[-1]:%-d %b}?"},
    ]


def rules_text(s: dict) -> str:
    w = s["windows"]
    span = (f"between {w[0][0][11:16]} and {w[0][1][11:16]} IST on {w[0][0][:10]}" if len(w) == 1 else
            f"in any one daily window {w[0][0][11:16]}-{w[0][1][11:16]} IST from {w[0][0][:10]} to {w[-1][0][:10]}")
    return (f"Resolves YES if Open-Meteo hourly precipitation at {s['lat']:.4f},{s['lon']:.4f} ({s['place']}) sums to "
            f"{s['threshold_mm']:g} mm or more {span}. Play money on a testnet; credits have no value.")


def rainfall(s: dict) -> list[float]:
    """Rain (mm) per window, from Open-Meteo (hourly value at T = rain in the hour before T)."""
    days = sorted({w[0][:10] for w in s["windows"]} | {w[1][:10] for w in s["windows"]})
    r = httpx.get("https://api.open-meteo.com/v1/forecast", timeout=20, params={
        "latitude": s["lat"], "longitude": s["lon"], "hourly": "precipitation", "timezone": "Asia/Kolkata",
        "start_date": days[0], "end_date": days[-1]})
    h = r.json()["hourly"]
    series = [(dt.datetime.fromisoformat(t).replace(tzinfo=IST), v or 0.0) for t, v in zip(h["time"], h["precipitation"])]
    out = []
    for a, b in s["windows"]:
        a, b = dt.datetime.fromisoformat(a), dt.datetime.fromisoformat(b)
        out.append(round(sum(v for t, v in series if a < t <= b), 1))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["balance", "deploy", "create", "status", "resolve"])
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if a.cmd in ("balance", "deploy"):
        from web3 import Web3
        w3 = Web3(Web3.HTTPProvider(config.CHAIN_RPC_URL))
        acct = w3.eth.account.from_key(config.CHAIN_PRIVATE_KEY)
        bal = w3.eth.get_balance(acct.address)
        print(f"operator {acct.address} on {config.CHAIN_NAME} (chain {w3.eth.chain_id}): "
              f"{w3.from_wei(bal, 'ether')} {config.CHAIN_GAS}")
        if a.cmd == "balance":
            return
        if market.deployment().get("address"):
            sys.exit(f"already deployed at {market.deployment()['address']} (edit contracts/deployments.json to redeploy)")
        if bal == 0:
            sys.exit(f"the operator wallet has no {config.CHAIN_GAS} for gas on {config.CHAIN_NAME}: fund it first")
        art = json.loads(market.ART.read_text())
        C = w3.eth.contract(abi=art["abi"], bytecode=art["bytecode"])
        tip = w3.to_wei(0.001, "gwei")
        tx = C.constructor().build_transaction({
            "from": acct.address, "nonce": w3.eth.get_transaction_count(acct.address), "chainId": w3.eth.chain_id,
            "maxFeePerGas": w3.eth.get_block("latest")["baseFeePerGas"] * 2 + tip, "maxPriorityFeePerGas": tip})
        tx["gas"] = int(w3.eth.estimate_gas(tx) * 1.2)
        h = w3.eth.send_raw_transaction(acct.sign_transaction(tx).raw_transaction)
        rc = w3.eth.wait_for_transaction_receipt(h, timeout=120)
        _save({"address": rc["contractAddress"], "chain_id": w3.eth.chain_id, "tx": rc["transactionHash"].to_0x_hex(),
               "block": rc["blockNumber"], "deployed_at": int(time.time()), "markets": {}})
        print("deployed", rc["contractAddress"], market.contract_url())
        return

    dep = market.deployment()
    if not dep.get("address"):
        sys.exit("not deployed yet: run `deploy` first")
    _, _, c = market._chain()

    if a.cmd == "create":
        have = {v.get("key") for v in dep["markets"].values()}
        for s in default_markets():
            if s["key"] in have:
                print("exists:", s["key"])
                continue
            close = int(dt.datetime.fromisoformat(s["windows"][0][0]).timestamp())
            if close <= time.time() + 600:
                print("skip (window already started):", s["key"])
                continue
            p = forecast_prob(s["lat"], s["lon"], s["windows"]) if s["start"] == "forecast" else s["start"]
            p = min(0.95, max(0.05, p if p is not None else 0.2))
            rc, tx = market.send(c.functions.createMarket(s["question"], rules_text(s), close, LIQUIDITY * market.ONE,
                                                          int(p * market.ONE)))
            mid = c.events.MarketCreated().process_receipt(rc)[0]["args"]["id"]
            dep["markets"][str(mid)] = {**{k: v for k, v in s.items() if k != "start"}, "start_price": p,
                                        "close": close, "created_at": int(time.time()), "tx": tx}
            _save(dep)
            print(f"market {mid}: {s['question']}  start {p:.0%}  {market.tx_url(tx)}")
        return

    if a.cmd == "status":
        for m in market.markets():
            print(f"#{m['id']} {m['outcome']:7s} YES {m['yes_price']:.0%}  vol {m['volume']:.0f}  "
                  f"closes {dt.datetime.fromtimestamp(m['close'], IST):%d %b %H:%M}  {m['question']}")
        return

    if a.cmd == "resolve":
        for m in market.markets():
            s = market.specs().get(m["id"])
            if m["outcome"] != "open" or not s:
                continue
            last_end = max(dt.datetime.fromisoformat(w[1]) for w in s["windows"])
            if dt.datetime.now(IST) < last_end + dt.timedelta(minutes=45):
                print(f"#{m['id']} not finished yet (last window ends {last_end:%d %b %H:%M})")
                continue
            mm = rainfall(s)
            yes = any(v >= s["threshold_mm"] for v in mm)
            note = (f"Open-Meteo rainfall {', '.join(f'{v:g} mm' for v in mm[:14])} vs threshold "
                    f"{s['threshold_mm']:g} mm -> {'YES' if yes else 'NO'}")
            print(f"#{m['id']} {note}")
            if not a.dry_run:
                _, tx = market.send(c.functions.resolve(m["id"], 1 if yes else 2, note[:300]))
                print("   resolved", market.tx_url(tx))


if __name__ == "__main__":
    main()
