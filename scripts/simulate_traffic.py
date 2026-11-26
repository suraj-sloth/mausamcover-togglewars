"""Synthetic stall-owner panel for the quote_style experiment.

Each simulated visitor is a fresh Flagsmith identity (sim-<id>). The script goes through the same steps as
the real app:
  1. Flagsmith assigns the variant (real multivariate split, nothing chosen here).
  2. The quote is priced and rendered with the real copy for that variant; the exposure goes to Flagsmith.
  3. A persona (stall type, schooling, past insurance experience, cash cushion...) READS that exact text and
     decides ACCEPT / ASK / IGNORE. With SARVAM_API_KEY this is Sarvam's chat model role-playing the persona;
     otherwise a transparent heuristic is used (see heuristic_decide) and labelled as such.
  4. ASK shows the clarification and asks again; ACCEPT goes to the test payment step (PAY / LEAVE).
  5. Conversion events (quote_accepted, asked_clarification, premium_paid) go to Flagsmith with the same identity.

Nothing here knows which arm "should" win. Simulated rows are stored with channel='sim' so /ops can
show real traffic separately.

  uv run python scripts/simulate_traffic.py --n 200 --workers 8
  uv run python scripts/simulate_traffic.py --n 50 --mode heuristic     # no LLM calls
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import os
import random
import re
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, engine, flags, quotes, sarvam  # noqa: E402

GOODS = ["clay diyas and lamps", "sweets and namkeen", "festive clothes", "toys and balloons", "rangoli colours",
         "chaat and snacks", "brass puja items", "bangles and jewellery", "paper lanterns", "dry fruits gift boxes"]
SCHOOL = ["no formal schooling", "studied till 5th", "studied till 10th", "finished 12th", "a college graduate"]
INSURANCE = ["has never bought any insurance", "has an LIC policy an agent sold to family",
             "once had a crop/shop claim rejected and distrusts insurers", "has health insurance through a scheme",
             "bought phone insurance once and never used it"]
CUSHION = ["no savings, borrowed stock money from a moneylender", "a small cushion that lasts a week or two",
           "comfortable savings"]
LANG = ["mostly reads Kannada, slow in English", "reads Hindi, basic English", "comfortable reading English"]
RAIN = ["lost two evenings to rain last Diwali", "has never had a bad rain evening at the mela",
        "remembers the 2022 cloudburst that emptied the market"]


def persona(rng: random.Random) -> dict:
    return {
        "goods": rng.choice(GOODS), "school": rng.choice(SCHOOL), "insurance": rng.choice(INSURANCE),
        "cushion": rng.choice(CUSHION), "reading": rng.choice(LANG), "rain": rng.choice(RAIN),
        "years": rng.randint(1, 25), "daily_sales": rng.choice([3000, 4500, 6000, 8000, 10000, 12000, 15000, 20000]),
        "mela": rng.choice(list(engine.MELAS)),
    }


def describe(p: dict) -> str:
    return (f"You run a stall selling {p['goods']} at a Bengaluru Diwali mela, for {p['years']} years. "
            f"You take about ₹{p['daily_sales']} on a good festive evening. You {p['school'].replace('a college', 'are a college')} "
            f"and {p['reading']}. You {p['insurance']}. Money: {p['cushion']}. You {p['rain']}. "
            "You are busy and practical; most offers you get on your phone you ignore.")


DECIDE_SYS = """You role-play a real person deciding what to do with a message on their phone. Stay in character.
Be realistic: many people ignore offers, some ask what it means, some accept. Answer with exactly one word on the
first line: {options}. On the second line, give your reason in at most 15 words, in character."""


def llm_decide(p: dict, message: str, options: list[str]) -> tuple[str, str]:
    out = sarvam.chat(DECIDE_SYS.format(options=" or ".join(options)),
                      f"{describe(p)}\n\nThe message you received:\n---\n{message}\n---\nWhat do you do?",
                      max_tokens=600, temperature=0.9)
    m = re.search(r"\b(" + "|".join(options) + r")\b", out.upper())
    return (m.group(1) if m else options[-1]), out.strip().splitlines()[-1][:120]


def heuristic_decide(p: dict, message: str, options: list[str], rng: random.Random) -> tuple[str, str]:
    """Plumbing test only: ignores the message entirely, so both arms convert at the same rate.
    Use it to check events reach Flagsmith; use --mode llm for a panel that actually reads the copy."""
    base = 0.2 - (0.08 if "distrusts" in p["insurance"] else 0)
    if "ASK" in options and rng.random() < 0.08:
        return "ASK", "heuristic"
    return ("ACCEPT" if rng.random() < max(0.02, base) else options[-1]), "heuristic"


def visit(i: int, mode: str, seed: int) -> dict:
    rng = random.Random(seed * 100003 + i)
    p = persona(rng)
    ident = f"sim-{uuid.UUID(int=rng.getrandbits(128)).hex[:12]}"
    decide = (lambda msg, opts: llm_decide(p, msg, opts)) if mode == "llm" else \
             (lambda msg, opts: heuristic_decide(p, msg, opts, rng))

    ev = flags.evaluate(ident, p["mela"])
    q = engine.make_quote(p["daily_sales"], p["mela"], ev.enabled["basis_gap_cover"], ev.cfg)
    pid = "SIM-" + uuid.uuid4().hex[:8].upper()
    db.save_policy(pid, ident, "en-IN", q.terms(), q.terms_hash(), "quoted", "", ident, ev.style,
                   ev.in_experiment, "sim")
    flags.expose(ev)
    db.log_event(pid, "exposure", {"style": ev.style, "variant": ev.variant, "in_experiment": ev.in_experiment})

    text = quotes.as_text(q, ev.style)
    choice, why = decide(text, ["ACCEPT", "ASK", "IGNORE"])
    asked = choice == "ASK"
    if asked:
        flags.track("asked_clarification", ident)
        db.log_event(pid, "asked_clarification", {"style": ev.style, "why": why})
        choice, why = decide(text + "\n\nYou asked what it means. Reply:\n" + quotes.CLARIFY, ["ACCEPT", "IGNORE"])
    paid = False
    if choice == "ACCEPT":
        flags.track("quote_accepted", ident)
        db.log_event(pid, "quote_accepted", {"style": ev.style, "why": why})
        pay_choice, _ = decide(f"Payment page: pay {quotes.inr(q.total_premium)} by UPI now to start your cover for "
                               f"{q.covered_days} festive evenings.", ["PAY", "LEAVE"])
        if pay_choice == "PAY":
            paid = True
            flags.track("premium_paid", ident, value=q.total_premium)
            db.log_event(pid, "premium_paid", {"style": ev.style, "amount": q.total_premium, "simulated": True})
    db.set_status(pid, "active" if paid else ("accepted" if choice == "ACCEPT" else "quoted"))
    return {"style": ev.style, "in_exp": ev.in_experiment, "choice": choice, "asked": asked, "paid": paid, "why": why}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=int.from_bytes(os.urandom(2), "big"))
    ap.add_argument("--mode", choices=["llm", "heuristic"], default="llm" if sarvam.enabled() else "heuristic")
    a = ap.parse_args()
    db.init()
    print(f"simulating {a.n} visitors, mode={a.mode}, seed={a.seed}")
    if not flags.evaluate("sim-probe", "commercial-street").in_experiment:
        print("WARNING: identities are not enrolled in a running experiment; Flagsmith will record no exposures.")

    rows = []
    with cf.ThreadPoolExecutor(a.workers) as ex:
        for n, r in enumerate(cf.as_completed([ex.submit(visit, i, a.mode, a.seed) for i in range(a.n)]), 1):
            try:
                rows.append(r.result())
            except Exception as e:
                print("visit failed:", e)
            if n % 25 == 0:
                print(f"  {n}/{a.n}")

    for s in flags.STYLES:
        rs = [r for r in rows if r["style"] == s]
        if rs:
            acc = sum(r["choice"] == "ACCEPT" for r in rs)
            print(f"{s:8s} shown={len(rs):4d} accepted={acc:3d} ({acc / len(rs):.1%}) "
                  f"asked={sum(r['asked'] for r in rs):3d} paid={sum(r['paid'] for r in rs):3d}")
    fs = flags._get()
    if fs:
        fs.close()  # send every buffered event before exiting
        print("events flushed to Flagsmith")


if __name__ == "__main__":
    main()
