"""Play-money rain markets on a testnet (contracts/MausamMarket.sol on Base Sepolia).

People trade without a wallet: the server signs every transaction with the operator key and pays the (testnet)
gas, so it is custodial. The contract still enforces balances, prices and payouts, and every trade is a public
transaction anyone can check on the block explorer. Credits are play money with no value.

Markets resolve from Open-Meteo hourly rainfall (scripts/markets.py), with the rule stored next to the deployment
in contracts/deployments.json so anyone can recompute the outcome.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from functools import lru_cache

from . import config

log = logging.getLogger("market")
ONE = 10**6
ART = config.ROOT / "contracts" / "MausamMarket.json"
DEPLOYMENTS = config.ROOT / "contracts" / "deployments.json"
OUTCOMES = ["open", "yes", "no", "invalid"]

_lock = threading.Lock()  # one operator key -> send transactions one at a time (nonce order)
_cache: dict[str, tuple[float, object]] = {}


class TradeError(Exception):
    """A trade the contract (or our checks) refused, with a message fit to show the person."""


def deployment() -> dict:
    try:
        return json.loads(DEPLOYMENTS.read_text()).get(config.CHAIN_NETWORK, {})
    except FileNotFoundError:
        return {}


def enabled() -> bool:
    return bool(config.CHAIN_PRIVATE_KEY and deployment().get("address"))


@lru_cache(maxsize=1)
def _chain():
    from web3 import Web3

    w3 = Web3(Web3.HTTPProvider(config.CHAIN_RPC_URL, request_kwargs={"timeout": 20}))
    acct = w3.eth.account.from_key(config.CHAIN_PRIVATE_KEY)
    abi = json.loads(ART.read_text())["abi"]
    contract = w3.eth.contract(address=Web3.to_checksum_address(deployment()["address"]), abi=abi)
    return w3, acct, contract


def user_key(identity: str) -> bytes:
    from web3 import Web3

    return Web3.keccak(text=identity)


def tx_url(tx: str) -> str:
    return f"{config.CHAIN_EXPLORER}/tx/{tx if tx.startswith('0x') else '0x' + tx}"


def contract_url() -> str:
    return f"{config.CHAIN_EXPLORER}/address/{deployment().get('address', '')}"


def _cached(key: str, ttl: float, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def _invalidate():
    _cache.clear()


def send(fn) -> tuple[dict, str]:
    """Sign and send one contract call as the operator; wait for it. -> (receipt, tx hash)."""
    w3, acct, _ = _chain()
    with _lock:
        try:
            gas = int(fn.estimate_gas({"from": acct.address}) * 1.25)
        except Exception as e:  # the contract would revert: surface its reason
            msg = str(e)
            for reason in ("not enough credits", "not enough shares", "price moved", "market closed",
                           "already redeemed", "not resolved", "not closed", "already resolved"):
                if reason in msg:
                    raise TradeError(reason) from None
            raise TradeError("the transaction would fail") from e
        base = w3.eth.get_block("latest")["baseFeePerGas"]
        tip = w3.to_wei(0.001, "gwei")
        tx = fn.build_transaction({
            "from": acct.address, "nonce": w3.eth.get_transaction_count(acct.address, "pending"), "gas": gas,
            "maxFeePerGas": base * 2 + tip, "maxPriorityFeePerGas": tip, "chainId": w3.eth.chain_id,
        })
        h = w3.eth.send_raw_transaction(acct.sign_transaction(tx).raw_transaction)
        receipt = w3.eth.wait_for_transaction_receipt(h, timeout=60)
    _invalidate()
    if receipt["status"] != 1:
        raise TradeError("the transaction failed on-chain")
    return receipt, receipt["transactionHash"].to_0x_hex()


def gas_ok() -> bool:
    """Is there enough testnet gas in the operator wallet to keep relaying trades? (cached 60 s)"""
    def load():
        w3, acct, _ = _chain()
        return w3.eth.get_balance(acct.address) / 1e18 >= config.MARKET_MIN_GAS
    try:
        return _cached("gas", 60, load)
    except Exception:
        return True  # RPC hiccup: let the trade try; send() reports real failures


# ---------------------------------------------------------------- reads


def specs() -> dict[int, dict]:
    """Resolution rules per market id (place, coordinates, windows, threshold), from contracts/deployments.json."""
    return {int(k): v for k, v in deployment().get("markets", {}).items()}


def markets() -> list[dict]:
    def load():
        _, _, c = _chain()
        out = []
        for i in range(c.functions.marketCount().call()):
            q, rules, close, yes_pool, no_pool, volume, outcome, note = c.functions.getMarket(i).call()
            price = no_pool / (yes_pool + no_pool)
            out.append({"id": i, "question": q, "rules": rules, "close": close, "yes_price": price,
                        "volume": volume / ONE, "outcome": OUTCOMES[outcome], "note": note,
                        "open": OUTCOMES[outcome] == "open" and time.time() < close, "spec": specs().get(i, {})})
        return out
    return _cached("markets", 5, load)


def market(mid: int) -> dict | None:
    return next((m for m in markets() if m["id"] == mid), None)


def account(identity: str) -> dict:
    """Credits and positions for one person. Before their first trade they hold the free grant (not yet on-chain)."""
    def load():
        _, _, c = _chain()
        u = user_key(identity)
        granted = c.functions.granted(u).call()
        bal = c.functions.balanceOf(u).call() / ONE if granted else 1000.0
        pos = {}
        for m in markets():
            y = c.functions.yesShares(m["id"], u).call() / ONE
            n = c.functions.noShares(m["id"], u).call() / ONE
            if y or n:
                pos[m["id"]] = {"yes": y, "no": n, "redeemed": c.functions.redeemed(m["id"], u).call()}
        return {"credits": bal, "granted": granted, "positions": pos}
    return _cached(f"acct:{identity}", 5, load)


def quote_buy(mid: int, yes: bool, credits: float) -> float:
    _, _, c = _chain()
    return c.functions.quoteBuy(mid, yes, int(credits * ONE)).call() / ONE


def quote_sell(mid: int, yes: bool, shares: float) -> float:
    _, _, c = _chain()
    return c.functions.quoteSell(mid, yes, int(shares * ONE)).call() / ONE


# ---------------------------------------------------------------- writes (operator relays for the person)


def _trade_event(receipt) -> dict:
    _, _, c = _chain()
    from web3.logs import DISCARD
    ev = c.events.Trade().process_receipt(receipt, errors=DISCARD)[0]["args"]
    return {"credits": ev["credits"] / ONE, "shares": ev["shares"] / ONE, "yes_price": ev["yesPriceE6"] / ONE}


def buy(identity: str, mid: int, yes: bool, credits: float) -> dict:
    _, _, c = _chain()
    expect = quote_buy(mid, yes, credits)
    receipt, tx = send(c.functions.buy(mid, user_key(identity), yes, int(credits * ONE), int(expect * ONE * 0.97)))
    t = _trade_event(receipt)
    from . import db
    db.log_trade(mid, identity, yes, True, t["credits"], t["shares"], t["yes_price"], tx)
    return {**t, "tx": tx}


def sell(identity: str, mid: int, yes: bool, shares: float) -> dict:
    _, _, c = _chain()
    expect = quote_sell(mid, yes, shares)
    receipt, tx = send(c.functions.sell(mid, user_key(identity), yes, int(shares * ONE), int(expect * ONE * 0.97)))
    t = _trade_event(receipt)
    from . import db
    db.log_trade(mid, identity, yes, False, t["credits"], t["shares"], t["yes_price"], tx)
    return {**t, "tx": tx}


def redeem(identity: str, mid: int) -> dict:
    _, _, c = _chain()
    receipt, tx = send(c.functions.redeem(mid, user_key(identity)))
    from web3.logs import DISCARD
    ev = c.events.Redeemed().process_receipt(receipt, errors=DISCARD)[0]["args"]
    return {"payout": ev["payout"] / ONE, "tx": tx}


def redeem_all(identity: str) -> list[dict]:
    """Collect winnings for every resolved market the person holds shares in and hasn't redeemed yet."""
    done = []
    for mid, p in account(identity)["positions"].items():
        m = market(mid)
        if m and m["outcome"] != "open" and not p["redeemed"]:
            try:
                done.append({"market": mid, **redeem(identity, mid)})
            except TradeError as e:
                log.warning("redeem %s failed: %s", mid, e)
    return done


# ---------------------------------------------------------------- price history (for charts)


def history(mid: int) -> list[tuple[float, float]]:
    """[(unix time, yes price)] from the local trade mirror, starting at the market's opening price."""
    from . import db
    spec = specs().get(mid, {})
    pts = [(spec.get("created_at", 0), spec.get("start_price", 0.5))] if spec else []
    pts += [(t["at"], t["yes_price"]) for t in db.trades(market_id=mid)]
    m = market(mid)
    if m:
        pts.append((min(time.time(), m["close"]), m["yes_price"]))
    return pts
