"""End-to-end: the web market pages + app/market.py against MausamMarket on an in-memory EVM.

  uv run --group chain-dev python tests/test_market_flow.py
"""
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
tmp = tempfile.mkdtemp()
os.environ.update(TELEGRAM_BOT_TOKEN="", OPS_PASSWORD="pw", DB_PATH=f"{tmp}/t.db", CHAIN_PRIVATE_KEY="11" * 32,
                  PUBLIC_BASE_URL="http://testserver")

from fastapi.testclient import TestClient  # noqa: E402
from web3 import EthereumTesterProvider, Web3  # noqa: E402

from app import flags, main, market  # noqa: E402

# local chain with a funded operator, contract deployed, plugged into app/market.py
prov = EthereumTesterProvider()
w3 = Web3(prov)
acct = w3.eth.account.from_key("0x" + "11" * 32)
w3.eth.send_transaction({"from": w3.eth.accounts[0], "to": acct.address, "value": w3.to_wei(10, "ether")})
art = json.loads(market.ART.read_text())
C = w3.eth.contract(abi=art["abi"], bytecode=art["bytecode"])
tx = C.constructor().build_transaction({"from": acct.address, "nonce": 0, "chainId": w3.eth.chain_id})
addr = w3.eth.wait_for_transaction_receipt(w3.eth.send_raw_transaction(acct.sign_transaction(tx).raw_transaction)).contractAddress
contract = w3.eth.contract(address=addr, abi=art["abi"])
dep = {"address": addr, "markets": {}}
market.deployment = lambda: dep
market._chain = lambda: (w3, acct, contract)
flags.env_enabled = lambda *a, **k: True

now = w3.eth.get_block("latest")["timestamp"]
rc, _ = market.send(contract.functions.createMarket("Will it rain at Commercial St 12-4 PM?", "rules", now + 3600,
                                                    5000 * market.ONE, 300_000))
dep["markets"]["0"] = {"start_price": 0.3, "created_at": time.time() - 60, "windows": [], "place": "x"}

import hashlib, hmac  # noqa: E401,E402
from app import config  # noqa: E402
config.TELEGRAM_BOT_TOKEN = "123:test-token"  # set after import so the real Telegram poller never starts


def tg_login(client, uid, username):
    """Simulate Telegram's Login Widget redirect, signed the way Telegram signs it."""
    data = {"id": str(uid), "first_name": "Test", "username": username, "auth_date": str(int(time.time()))}
    check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    data["hash"] = hmac.new(hashlib.sha256(config.TELEGRAM_BOT_TOKEN.encode()).digest(), check.encode(),
                            hashlib.sha256).hexdigest()
    return client.get("/auth/telegram", params={**data, "next": "/markets/0"}, follow_redirects=False)


c = TestClient(main.app)
print("home has market link:", "/markets" in c.get("/").text)
r = c.post("/markets/0/trade", data={"side": "yes", "action": "buy", "amount": 100}, follow_redirects=False)
print("trade before login ->", r.headers["location"][:60])
print("page before login shows login button:", "telegram-widget.js" in c.get("/markets/0").text)
forged = TestClient(main.app)
r = forged.get("/auth/telegram", params={"id": "1", "first_name": "x", "auth_date": str(int(time.time())), "hash": "00"},
               follow_redirects=False)
print("forged login ->", r.headers["location"][:50], "| cookie set:", "mc_tg" in forged.cookies)
r = tg_login(c, 4242, "stallowner"); print("login ->", r.status_code, r.headers["location"], "| cookie set:", "mc_tg" in c.cookies)
print("signed in shown:", "@stallowner" in c.get("/markets/0").text)
r = c.get("/markets"); print("list", r.status_code, "30% shown:", "30%" in r.text)
r = c.get("/markets/0"); print("detail", r.status_code)
print("quote 100 yes:", c.get("/markets/0/quote?side=yes&credits=100").json())
r = c.post("/markets/0/trade", data={"side": "yes", "action": "buy", "amount": 100}, follow_redirects=False)
loc = r.headers["location"]; print("buy ->", r.status_code, loc[:90])
assert "ok=0x" in loc, loc
r = c.get(loc); print("after buy: price", re.search(r'class="chance">(\d+)%', r.text).group(1) + "%",
                      "| tx link:", "basescan.org/tx/0x" in r.text, "| position:", "Your position" in r.text)
acct_ = market.account(main.identity_for("telegram", "telegram:4242"))
print("credits", acct_["credits"], "positions", acct_["positions"])
r = c.post("/markets/0/trade", data={"side": "yes", "action": "buy", "amount": 5000}, follow_redirects=False)
print("over limit ->", r.headers["location"][:80])
r = c.post("/markets/0/trade", data={"side": "yes", "action": "sell", "amount": acct_["positions"][0]["yes"] / 2},
           follow_redirects=False); print("sell half ->", r.headers["location"][:70])
stranger = TestClient(main.app)
tg_login(stranger, 999, "someoneelse")
r = stranger.post("/markets/0/trade", data={"side": "no", "action": "sell", "amount": 10}, follow_redirects=False)
print("stranger sells shares they don't have ->", r.headers["location"][:80])

# close, resolve YES, collect
prov.ethereum_tester.time_travel(now + 3700); prov.ethereum_tester.mine_blocks(1); market._invalidate()
market.send(contract.functions.resolve(0, 1, "Open-Meteo 3.2 mm -> YES"))
r = c.get("/portfolio"); print("portfolio shows collect:", "Collect winnings" in r.text)
r = c.post("/portfolio/collect", follow_redirects=False); print("collect ->", r.headers["location"])
print("final credits", market.account(main.identity_for("telegram", "telegram:4242"))["credits"])
print("market page resolved:", "Resolved YES" in c.get("/markets/0").text)
