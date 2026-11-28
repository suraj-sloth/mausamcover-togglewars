"""The two arms of the experiment. Same offer, same numbers, same price: only the framing differs.

control ("terms"): how insurers usually present parametric cover, i.e. trigger, window, payout, premium.
story:             the same numbers told as the bad day the person is already afraid of.

Hypothesis: first-time buyers in informal work (a mela stall, a street-food cart, a farmer at harvest) don't think
in millimetres of rain. Showing the loss they already fear makes more of them accept cover than the policy terms
do, without making them more confused (guardrail: asked_clarification).

Each business type has one story and one terms text. Every number in the story also appears in the terms.
"""

from __future__ import annotations

from .engine import Quote

FOOTER = "Hackathon demo: not real insurance, test payment only."


def inr(n: int | float) -> str:
    n = int(n)
    s = str(n)
    if len(s) <= 3:
        return "₹" + s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return "₹" + ",".join(parts) + "," + tail


def _story(q: Quote) -> tuple[str, list[str]]:
    hrs = {"mela": "between 4 and 10 PM", "street": "between 5 and 11 PM", "farm": "between 6 AM and 6 PM"}[q.business]
    trigger = f"({q.rain_threshold_mm:.0f} mm or more {hrs})"
    pay = (f"you get {inr(q.layer1_payout_per_day)} for that {q.unit}, for up to 3 bad {q.unit}s "
           f"({inr(q.layer1_cap)}).")
    if q.business == "street":
        return "Don't let one rainy weekend night wash out your stall", [
            f"Picture a Saturday night at {q.mela_name}. The tawa is hot, and on a good night you take "
            f"{inr(q.daily_sales)}.",
            "Then the rain comes down at 8. People run for autos, and nobody stops to eat.",
            f"With MausamCover, if that rain is heavy {trigger}, {pay}",
        ]
    if q.business == "farm":
        crop = q.crop or "harvest"
        return "Don't let one storm spoil a season's work", [
            f"Picture your {crop} in {q.mela_name}, ready to harvest and worth about {inr(q.daily_sales)}.",
            "Then an unseasonal storm hits just as picking starts. A season's work is lying in the field.",
            f"With MausamCover, if a day brings heavy rain {trigger}, {pay}",
        ]
    lines = [
        f"Picture Diwali Saturday, 7 PM at {q.mela_name}. On a good evening your stall takes {inr(q.daily_sales)}.",
        "Then the sky opens. The street empties in ten minutes.",
        f"With MausamCover, if that downpour is heavy {trigger}, {pay}",
    ]
    if q.layer2_offered:
        lines.append(
            f"And if the rain is short but the crowd still stays home, so sales across the whole mela fall by "
            f"30% or more, you get {inr(q.layer2_payout)} anyway.")
    return "Don't let one rainy evening take your Diwali", lines


def _terms(q: Quote) -> list[str]:
    period = {"mela": f"{q.covered_days} covered evenings", "street": f"{q.covered_days} covered weekend nights",
              "farm": f"{q.covered_days} covered harvest days"}[q.business]
    basis = {"mela": "", "street": "",
             "farm": f" ({q.layer1_payout_per_day * 100 // max(q.daily_sales, 1)}% of declared harvest value "
                     f"{inr(q.daily_sales)})"}[q.business]
    where = q.mela_name + (f", {q.crop}" if q.crop else "")
    lines = [
        f"Policy: {where}, {period}, window {q.window} IST.",
        f"Cover 1 (rain): trigger rain ≥ {q.rain_threshold_mm:.0f} mm in window (Open-Meteo, "
        f"{q.lat:.3f},{q.lon:.3f}). Payout {inr(q.layer1_payout_per_day)} per trigger {q.unit}{basis}, "
        f"max {inr(q.layer1_cap)}. Premium {inr(q.layer1_premium)}.",
    ]
    if q.layer2_offered:
        lines.append(
            f"Cover 2 (basis gap): trigger pooled mela sales index down ≥ 30% vs baseline. "
            f"Payout {inr(q.layer2_payout)}, once. Premium {inr(q.layer2_premium)} "
            f"(market-implied probability {q.market_prob_yes * 100:.0f}%).")
    return lines


def render(q: Quote, style: str) -> dict:
    """-> {'title': str, 'lines': [str], 'cta': str}. Telegram joins lines; the web page lists them."""
    per_day = round(q.total_premium / q.covered_days)
    if style == "story":
        title, lines = _story(q)
        what = {"mela": "festive evenings", "street": "weekend nights", "farm": "harvest days"}[q.business]
        lines.append(f"All {q.covered_days} {what}: {inr(q.total_premium)} (about {inr(per_day)} "
                     f"{'an' if q.unit[0] in 'aeiou' else 'a'} {q.unit}).")
        return {"title": title, "lines": lines, "cta": "Cover me"}
    return {"title": "Your MausamCover quote", "lines": [*_terms(q), f"Total premium: {inr(q.total_premium)}."],
            "cta": "Cover me"}


def as_text(q: Quote, style: str) -> str:
    r = render(q, style)
    return "\n\n".join([r["title"], *r["lines"], FOOTER])


_CLARIFY = {
    "mela": ("How it works, simply: you pay once for the festive week. We watch the rain at your mela from 4 to "
             "10 PM every evening. If it rains hard, money comes to you automatically, no claim form. If the rain "
             "is light but the whole mela loses its crowd, the second cover pays. You pay the same either way."),
    "street": ("How it works, simply: you pay once for the weekend nights this month. We watch the rain at your "
               "street from 5 to 11 PM. If it rains hard, money comes to you automatically, no claim form. "
               "You pay the same whether it rains or not."),
    "farm": ("How it works, simply: you pay once for the harvest fortnight. We watch the rain over your area from "
             "6 AM to 6 PM every day. If a day brings heavy rain, money comes to you automatically, no claim form "
             "and no field inspection. You pay the same whether it rains or not."),
}


def clarify(q: Quote) -> str:
    return _CLARIFY.get(q.business, _CLARIFY["mela"])


CLARIFY = _CLARIFY["mela"]
