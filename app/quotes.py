"""The two arms of the experiment. Same offer, same numbers, same price: only the framing differs.

control ("terms"): how insurers usually present parametric cover, i.e. trigger, window, payout, premium.
story:             the same numbers told as the evening the owner is afraid of.

Hypothesis: first-time buyers at a festive mela don't think in millimetres of rain. Showing the loss they
already fear ("Diwali Saturday, 7 PM, the street empties") makes more of them accept cover than the
policy terms do, without making them more confused (guardrail: asked_clarification).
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


def render(q: Quote, style: str) -> dict:
    """-> {'title': str, 'lines': [str], 'cta': str}. Telegram joins lines; the web page lists them."""
    per_day = round(q.total_premium / q.covered_days)
    if style == "story":
        lines = [
            f"Picture Diwali Saturday, 7 PM at {q.mela_name}. On a good evening your stall takes {inr(q.daily_sales)}.",
            f"Then the sky opens. The street empties in ten minutes.",
            f"With MausamCover, if that downpour is heavy ({q.rain_threshold_mm:.0f} mm or more between 4 and 10 PM), "
            f"you get {inr(q.layer1_payout_per_day)} for that evening, for up to 3 bad evenings ({inr(q.layer1_cap)}).",
        ]
        if q.layer2_offered:
            lines.append(
                f"And if the rain is short but the crowd still stays home, so sales across the whole mela fall by "
                f"30% or more, you get {inr(q.layer2_payout)} anyway.")
        lines.append(f"All {q.covered_days} festive evenings: {inr(q.total_premium)} (about {inr(per_day)} a day).")
        return {"title": "Don't let one rainy evening take your Diwali", "lines": lines,
                "cta": "Cover me"}

    lines = [
        f"Policy: {q.mela_name}, {q.covered_days} covered evenings, window {q.window} IST.",
        f"Cover 1 (rain): trigger rain ≥ {q.rain_threshold_mm:.0f} mm in window (Open-Meteo, "
        f"{q.lat:.3f},{q.lon:.3f}). Payout {inr(q.layer1_payout_per_day)} per trigger evening, "
        f"max {inr(q.layer1_cap)}. Premium {inr(q.layer1_premium)}.",
    ]
    if q.layer2_offered:
        lines.append(
            f"Cover 2 (basis gap): trigger pooled mela sales index down ≥ 30% vs baseline. "
            f"Payout {inr(q.layer2_payout)}, once. Premium {inr(q.layer2_premium)} "
            f"(market-implied probability {q.market_prob_yes * 100:.0f}%).")
    lines.append(f"Total premium: {inr(q.total_premium)}.")
    return {"title": "Your MausamCover quote", "lines": lines, "cta": "Cover me"}


def as_text(q: Quote, style: str) -> str:
    r = render(q, style)
    return "\n\n".join([r["title"], *r["lines"], FOOTER])


CLARIFY = ("How it works, simply: you pay once for the festive week. We watch the rain at your mela from 4 to "
           "10 PM every evening. If it rains hard, money comes to you automatically, no claim form. If the rain "
           "is light but the whole mela loses its crowd, the second cover pays. You pay the same either way.")
