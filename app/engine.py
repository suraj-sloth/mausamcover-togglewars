"""Quote + settlement engine. Pure Python, no I/O.

Layer 1 = parametric rain cover (off-chain, "traditional insurer" rail).
Layer 2 = basis-gap cover on a pooled mela sales index, priced by a simulated
          LMSR prediction market.

All numbers are illustrative and synthetic. This is a hackathon simulation,
not an insurance product.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import asdict, dataclass, field

# ---------------------------------------------------------------- defaults

DEFAULTS = {
    "rain_threshold_mm": 15.0,      # Layer 1 trigger: rain in the evening window
    "window": "16:00-22:00",        # local time (Asia/Kolkata)
    "covered_days": 7,              # festive week
    "layer1_payout_pct": 0.40,      # of typical daily sales, per trigger day
    "layer1_max_days": 3,           # weekly cap = payout x max_days
    "layer1_trigger_prob": 0.12,    # synthetic historical P(trigger day), Nov, Bengaluru
    "layer1_loading": 1.30,
    "layer2_drop_threshold": 0.30,  # pooled index must fall >= 30%
    "layer2_payout_pct": 0.75,      # of typical daily sales, once per week
    "market_loading": 1.25,
    "lmsr_liquidity_b": 200.0,
}

MELAS = {
    "commercial-street": {"name": "Commercial Street Diwali Mela", "lat": 12.9822, "lon": 77.6083},
    "malleshwaram": {"name": "Malleshwaram Festive Bazaar", "lat": 13.0035, "lon": 77.5709},
    "jayanagar": {"name": "Jayanagar 4th Block Mela", "lat": 12.9250, "lon": 77.5938},
    "chickpet": {"name": "Chickpet Diwali Market", "lat": 12.9700, "lon": 77.5770},
    "basavanagudi": {"name": "Basavanagudi Festive Fair", "lat": 12.9422, "lon": 77.5760},
}

# Who the cover is for. Same pricing formula for all: payout = payout_pct x the amount the person gives us, paid
# per "bad" covered day (rain >= trigger in the window), up to max_days; premium = expected bad days x payout x
# loading. trigger_prob is a synthetic historical frequency for that place and season. The basis-gap layer
# (pooled sales index) exists only for melas, where the stalls form a pool.
BUSINESSES = {
    "mela": {
        "label": "Festive mela stall", "emoji": "🪔", "blurb": "Cover for the 7 Diwali-week evenings", "places": MELAS,
        "covered_days": 7, "window": "16:00-22:00", "unit": "evening", "period": "festive week",
        "rain_threshold_mm": 15.0, "trigger_prob": 0.12, "payout_pct": 0.40, "max_days": 3,
        "amount_q": "How much do you sell on a good festive evening?",
        "amount_presets": [3000, 5000, 8000, 12000, 20000], "amount_default": 8000,
    },
    "street": {
        "label": "Street food / weekend market", "emoji": "🍢", "blurb": "Cover for 8 weekend nights this monsoon",
        "places": {
            "vv-puram": {"name": "VV Puram Food Street", "lat": 12.9499, "lon": 77.5737},
            "shivajinagar": {"name": "Shivajinagar evening market", "lat": 12.9857, "lon": 77.6057},
            "jayanagar-complex": {"name": "Jayanagar Complex food lane", "lat": 12.9295, "lon": 77.5826},
            "koramangala": {"name": "Koramangala food street", "lat": 12.9352, "lon": 77.6245},
            "malleshwaram-8th": {"name": "Malleshwaram 8th Cross", "lat": 13.0031, "lon": 77.5643},
        },
        "covered_days": 8, "window": "17:00-23:00", "unit": "night", "period": "monsoon month of weekend nights",
        "rain_threshold_mm": 12.0, "trigger_prob": 0.13, "payout_pct": 0.40, "max_days": 3,
        "amount_q": "How much do you sell on a good weekend night?",
        "amount_presets": [2000, 3500, 5000, 8000, 12000], "amount_default": 4000,
    },
    "farm": {
        "label": "Farmer at harvest", "emoji": "🌾", "blurb": "Cover for the 14 days of harvest",
        "places": {
            "kolar": {"name": "Kolar", "crop": "tomatoes", "lat": 13.1362, "lon": 78.1292},
            "mandya": {"name": "Mandya", "crop": "paddy", "lat": 12.5218, "lon": 76.8951},
            "chikkaballapur": {"name": "Chikkaballapur", "crop": "grapes", "lat": 13.4355, "lon": 77.7315},
            "hassan": {"name": "Hassan", "crop": "potatoes", "lat": 13.0072, "lon": 76.0962},
            "tumakuru": {"name": "Tumakuru", "crop": "ragi", "lat": 13.3392, "lon": 77.1140},
        },
        "covered_days": 14, "window": "06:00-18:00", "unit": "day", "period": "harvest fortnight",
        "rain_threshold_mm": 25.0, "trigger_prob": 0.035, "payout_pct": 0.10, "max_days": 3,
        "amount_q": "Roughly what is this harvest worth?",
        "amount_presets": [50000, 100000, 200000, 400000, 800000], "amount_default": 150000,
    },
}


def business(key: str) -> tuple[str, dict]:
    return (key, BUSINESSES[key]) if key in BUSINESSES else ("mela", BUSINESSES["mela"])


OTHER = "other"  # a place the person typed; main.py looks up its coordinates (Open-Meteo geocoding)


def place(business_key: str, place_key: str, custom: dict | None = None) -> tuple[str, dict]:
    b = business(business_key)[1]
    if place_key == OTHER and custom and custom.get("name"):
        return OTHER, {"name": custom["name"][:60], "lat": float(custom["lat"]), "lon": float(custom["lon"]),
                       **({"crop": custom["crop"]} if custom.get("crop") else {})}
    return (place_key, b["places"][place_key]) if place_key in b["places"] else next(iter(b["places"].items()))


def round_inr(x: float) -> int:
    return int(round(x / 10.0) * 10)


# ---------------------------------------------------------------- LMSR market


@dataclass
class LMSRMarket:
    """Binary LMSR market maker. q_yes / q_no = outstanding shares."""

    question: str
    b: float
    q_yes: float = 0.0
    q_no: float = 0.0
    trades: list[dict] = field(default_factory=list)

    def _cost(self, qy: float, qn: float) -> float:
        m = max(qy, qn) / self.b  # log-sum-exp for stability
        return self.b * (m + math.log(math.exp(qy / self.b - m) + math.exp(qn / self.b - m)))

    def price_yes(self) -> float:
        ey, en = math.exp(self.q_yes / self.b), math.exp(self.q_no / self.b)
        return ey / (ey + en)

    def buy(self, trader: str, side: str, shares: float) -> float:
        before = self._cost(self.q_yes, self.q_no)
        if side == "YES":
            self.q_yes += shares
        else:
            self.q_no += shares
        cost = self._cost(self.q_yes, self.q_no) - before
        self.trades.append({
            "trader": trader, "side": side, "shares": round(shares, 2),
            "cost": round(cost, 2), "price_yes_after": round(self.price_yes(), 4),
        })
        return cost


# Seeded, deterministic synthetic traders (no real stakes).
SEED_TRADERS = [
    ("weather-forecaster-1", "YES", 90),
    ("stall-owners-hedging", "YES", 120),
    ("liquidity-provider", "NO", 260),
    ("weather-forecaster-2", "NO", 80),
    ("local-trader", "YES", 40),
    ("liquidity-provider", "NO", 120),
]


def build_market(mela_key: str, b: float) -> LMSRMarket:
    mela = MELAS.get(mela_key, MELAS["commercial-street"])
    mkt = LMSRMarket(
        question=f"Will the pooled sales index of {mela['name']} stalls fall >=30% "
                 f"vs baseline on any covered evening?",
        b=b,
    )
    for trader, side, shares in SEED_TRADERS:
        mkt.buy(trader, side, shares)
    return mkt


# ---------------------------------------------------------------- quote


@dataclass
class Quote:
    mela_key: str
    mela_name: str
    lat: float
    lon: float
    daily_sales: int
    covered_days: int
    window: str
    # layer 1
    rain_threshold_mm: float
    layer1_payout_per_day: int
    layer1_cap: int
    layer1_premium: int
    # layer 2 (None if not offered)
    layer2_offered: bool
    layer2_payout: int | None = None
    layer2_premium: int | None = None
    market_prob_yes: float | None = None
    market_question: str | None = None
    # who it is for (older stored quotes predate this and are mela quotes)
    business: str = "mela"
    unit: str = "evening"
    crop: str | None = None

    @property
    def total_premium(self) -> int:
        return self.layer1_premium + (self.layer2_premium or 0)

    def terms(self) -> dict:
        """The priced terms. Changing any of them changes the hash."""
        d = asdict(self)
        d["total_premium"] = self.total_premium
        return d

    def terms_hash(self) -> str:
        blob = json.dumps(self.terms(), sort_keys=True, separators=(",", ":")).encode()
        return "0x" + hashlib.sha3_256(blob).hexdigest()


def make_quote(daily_sales: int, mela_key: str, layer2_enabled: bool, cfg: dict | None = None,
               business_key: str = "mela", custom_place: dict | None = None) -> Quote:
    """daily_sales = the amount the person tells us: sales per good day/evening/night, or harvest value (farm)."""
    c = {**DEFAULTS, **(cfg or {})}
    bkey, b = business(business_key)
    mela_key, pl = place(bkey, mela_key, custom_place)
    # Remote config from Flagsmith (rain_threshold_mm) tunes the mela trigger; other businesses use their own.
    threshold = float(c["rain_threshold_mm"]) if bkey == "mela" else b["rain_threshold_mm"]

    l1_payout = round_inr(daily_sales * b["payout_pct"])
    l1_cap = l1_payout * int(b["max_days"])
    expected_trigger_days = min(b["trigger_prob"] * b["covered_days"], b["max_days"])
    l1_premium = round_inr(expected_trigger_days * l1_payout * c["layer1_loading"])
    layer2_enabled = layer2_enabled and bkey == "mela" and mela_key != OTHER  # the pool is per known mela

    q = Quote(
        mela_key=mela_key, mela_name=pl["name"], lat=pl["lat"], lon=pl["lon"],
        daily_sales=int(daily_sales), covered_days=int(b["covered_days"]), window=b["window"],
        rain_threshold_mm=threshold,
        layer1_payout_per_day=l1_payout, layer1_cap=l1_cap, layer1_premium=l1_premium,
        layer2_offered=layer2_enabled, business=bkey, unit=b["unit"], crop=pl.get("crop"),
    )
    if layer2_enabled:
        mkt = build_market(mela_key, float(c["lmsr_liquidity_b"]))
        p = mkt.price_yes()
        l2_payout = round_inr(daily_sales * c["layer2_payout_pct"])
        q.layer2_payout = l2_payout
        q.layer2_premium = round_inr(p * l2_payout * c["market_loading"])
        q.market_prob_yes = round(p, 4)
        q.market_question = mkt.question
    return q


# ---------------------------------------------------------------- scenarios

# Each scenario = one covered evening. Rain is total mm in the window; the
# pooled index is generated from 20 synthetic stalls around a target drop.
SCENARIOS = {
    "A": {"label": "Heavy rain evening", "rain_mm": 32.0, "rain_note": "steady rain through the window",
          "target_drop": 0.45},
    "B": {"label": "Evening burst (basis risk)", "rain_mm": 9.0,
          "rain_note": "short intense burst at peak hours", "target_drop": 0.38},
    "C": {"label": "Rain, crowds came anyway", "rain_mm": 18.0, "rain_note": "light rain spread over the window",
          "target_drop": 0.05},
}


def pooled_index(target_drop: float, n_stalls: int = 20, seed: int = 7) -> dict:
    rng = random.Random(seed + int(target_drop * 1000))
    stalls = []
    for i in range(n_stalls):
        baseline = rng.randint(4000, 15000)
        drop = max(-0.2, min(0.95, rng.gauss(target_drop, 0.08)))
        stalls.append({"stall": f"S{i + 1:02d}", "baseline": baseline, "actual": int(baseline * (1 - drop))})
    total_b = sum(s["baseline"] for s in stalls)
    total_a = sum(s["actual"] for s in stalls)
    return {"stalls": stalls, "index_drop": round(1 - total_a / total_b, 4), "synthetic": True}


@dataclass
class Settlement:
    scenario: str
    rain_mm: float
    index_drop: float
    layer1_fired: bool
    layer1_paid: int
    layer2_fired: bool
    layer2_paid: int
    explanation: str

    @property
    def total_paid(self) -> int:
        return self.layer1_paid + self.layer2_paid


def settle(q: Quote, scenario_key: str) -> Settlement:
    s = SCENARIOS[scenario_key]
    idx = pooled_index(s["target_drop"])
    rain = s["rain_mm"]
    l1 = rain >= q.rain_threshold_mm
    l2 = q.layer2_offered and idx["index_drop"] >= DEFAULTS["layer2_drop_threshold"]
    l1_paid = q.layer1_payout_per_day if l1 else 0
    l2_paid = (q.layer2_payout or 0) if l2 else 0

    parts = [
        f"Rain {rain:.0f} mm in {q.window} ({s['rain_note']}); trigger is {q.rain_threshold_mm:.0f} mm, "
        f"so rain cover {'PAYS' if l1 else 'does not pay'}.",
    ]
    if q.business != "mela":  # no pooled index outside melas
        return Settlement(scenario_key, rain, 0.0, l1, l1_paid, False, 0, " ".join(parts))
    parts.append(f"Pooled mela sales fell {idx['index_drop'] * 100:.0f}% (threshold 30%).")
    if q.layer2_offered:
        parts.append(f"Basis-gap cover {'PAYS' if l2 else 'does not pay'}.")
    if not l1 and idx["index_drop"] >= DEFAULTS["layer2_drop_threshold"]:
        parts.append("This is basis risk: the rain gauge missed a real loss"
                     + (", and the basis-gap cover closed the gap." if l2 else "."))
    if l1 and idx["index_drop"] < DEFAULTS["layer2_drop_threshold"]:
        parts.append("Basis risk the other way: the trigger fired though sales held up.")
    return Settlement(scenario_key, rain, idx["index_drop"], l1, l1_paid, l2, l2_paid, " ".join(parts))
