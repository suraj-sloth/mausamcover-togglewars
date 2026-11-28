"""MausamMarket on an in-memory EVM (eth-tester / py-evm).

  uv run --with "eth-tester[py-evm]" --with web3 python tests/test_market_contract.py
"""
import json
import time
from pathlib import Path

from web3 import EthereumTesterProvider, Web3

art = json.loads((Path(__file__).resolve().parent.parent / "contracts" / "MausamMarket.json").read_text())
prov = EthereumTesterProvider()
w3 = Web3(prov)
op, other = w3.eth.accounts[0], w3.eth.accounts[1]
C = w3.eth.contract(abi=art["abi"], bytecode=art["bytecode"])
addr = w3.eth.wait_for_transaction_receipt(C.constructor().transact({"from": op})).contractAddress
m = w3.eth.contract(address=addr, abi=art["abi"])
ONE = 10**6
alice, bob = Web3.keccak(text="web-alice"), Web3.keccak(text="web-bob")


def tx(fn, sender=op):
    return w3.eth.wait_for_transaction_receipt(fn.transact({"from": sender}))


def fails(fn, sender=op, why=""):
    try:
        fn.transact({"from": sender})
    except Exception as e:
        assert why in str(e), (why, str(e))
        return True
    raise AssertionError("expected failure: " + why)


now = w3.eth.get_block("latest")["timestamp"]
tx(m.functions.createMarket("Rain >=15mm at Commercial St, Sat 4-10 PM?", "Open-Meteo hourly, 12.982,77.608",
                            now + 3600, 500 * ONE, 120_000))
p0 = m.functions.yesPrice(0).call()
print("start YES price", p0 / ONE)
assert abs(p0 - 120_000) <= 2

# buy YES moves price up; buy NO moves it down; balances enforced
tx(m.functions.buy(0, alice, True, 100 * ONE, 0))
sh = m.functions.yesShares(0, alice).call()
p1 = m.functions.yesPrice(0).call()
print(f"alice spent 100 on YES -> {sh / ONE:.2f} shares (avg {100 * ONE / sh:.3f}), price now {p1 / ONE:.3f}")
assert p1 > p0 and sh > 100 * ONE  # cheap shares at 12%
assert m.functions.balanceOf(alice).call() == 900 * ONE  # 1000 granted on first trade
tx(m.functions.buy(0, bob, False, 200 * ONE, 0))
p2 = m.functions.yesPrice(0).call()
assert p2 < p1
fails(m.functions.buy(0, bob, False, 900 * ONE, 0), why="not enough credits")
fails(m.functions.buy(0, alice, True, 10 * ONE, 10**30), why="price moved")
fails(m.functions.buy(0, alice, True, 10 * ONE, 0), sender=other, why="operator only")

# sell half back: gets credits, price falls, can't sell more than held
half = sh // 2
q = m.functions.quoteSell(0, True, half).call()
tx(m.functions.sell(0, alice, True, half, q))
print(f"alice sold {half / ONE:.2f} YES for {q / ONE:.2f} credits; price {m.functions.yesPrice(0).call() / ONE:.3f}")
assert m.functions.yesShares(0, alice).call() == sh - half
fails(m.functions.sell(0, alice, True, sh, 0), why="not enough shares")

# round trip never makes money (no free credits from rounding)
before = m.functions.balanceOf(bob).call()
tx(m.functions.buy(0, bob, True, 50 * ONE, 0))
s2 = m.functions.yesShares(0, bob).call()
tx(m.functions.sell(0, bob, True, s2, 0))
after = m.functions.balanceOf(bob).call()
print(f"bob round trip 50 credits -> back {(after - before + 50 * ONE) / ONE:.6f}")
assert after <= before

# can't resolve early; resolve after close; trading closed; winners paid 1 credit per share
fails(m.functions.resolve(0, 1, "early"), why="not closed")
prov.ethereum_tester.time_travel(now + 3601)
prov.ethereum_tester.mine_blocks(1)
fails(m.functions.buy(0, alice, True, 10 * ONE, 0), why="market closed")
tx(m.functions.resolve(0, 1, "Open-Meteo: 21.4 mm 16:00-22:00"))
a_bal, a_yes = m.functions.balanceOf(alice).call(), m.functions.yesShares(0, alice).call()
tx(m.functions.redeem(0, alice))
assert m.functions.balanceOf(alice).call() == a_bal + a_yes
tx(m.functions.redeem(0, bob))  # bob holds only NO -> 0
fails(m.functions.redeem(0, alice), why="already redeemed")
print("resolved YES: alice paid", a_yes / ONE, "credits")

# uneven start odds both ways
now = w3.eth.get_block("latest")["timestamp"]
tx(m.functions.createMarket("q", "r", now + 100, 100 * ONE, 800_000))
assert abs(m.functions.yesPrice(1).call() - 800_000) <= 2
print("all contract tests passed;", "gas per buy ~", tx(m.functions.buy(1, alice, True, 5 * ONE, 0)).gasUsed)
