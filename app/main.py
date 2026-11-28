"""MausamCover: festive-week rain cover for mela stall owners, with a Flagsmith A/B test on how the quote is told.

Run:  uv run uvicorn app.main:app --reload --port 8080
  /          public quote page (shareable; this is where real traffic comes from)
  /ops       operator console: experiment tally, conversations, policies, settlement scenarios
  Telegram   @mausamcover_bot (long polling, no webhook needed)
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import threading
import time
import uuid

from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import channels, config, db, engine, flags, guard, market, quotes, sarvam, tglogin

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines include Telegram URLs, which carry the bot token


class _RedactTokens(logging.Filter):
    """Telegram API URLs embed the bot token (…/bot<id>:<secret>/…); keep it out of logs and error messages."""
    _re = re.compile(r"bot\d+:[A-Za-z0-9_-]+")

    def filter(self, record):
        record.msg = self._re.sub("bot<redacted>", record.getMessage())
        record.args = ()
        return True


for _h in logging.getLogger().handlers:
    _h.addFilter(_RedactTokens())
log = logging.getLogger("app")

app = FastAPI(title="MausamCover (simulation)")
config.MEDIA_DIR.mkdir(exist_ok=True)
app.mount("/media", StaticFiles(directory=config.MEDIA_DIR), name="media")
templates = Jinja2Templates(directory=str(config.ROOT / "app" / "templates"))
templates.env.globals["inr"] = quotes.inr
templates.env.globals["chain"] = {"name": config.CHAIN_NAME, "explorer": config.CHAIN_EXPLORER_NAME}
templates.env.filters["ist"] = lambda ts: time.strftime(
    "%a %-d %b, %-I:%M %p IST", time.gmtime(int(ts) + 19800))
db.init()

COOKIE = "mc_id"


def identity_for(channel: str, raw: str) -> str:
    """Stable Flagsmith identity per person. Phone numbers / chat ids are hashed, never sent to Flagsmith."""
    if channel == "web":
        return f"web-{raw}"
    return f"{channel[:2]}-" + hashlib.sha256(raw.encode()).hexdigest()[:16]


# ---------------------------------------------------------------- quoting (shared by web + chat)


def create_quote(identity: str, phone: str, channel: str, language: str, amount: int, place: str,
                 business: str = "mela", custom_place: dict | None = None):
    """Evaluate flags once, price the quote, store it. Exposure is recorded by the caller when it is shown."""
    business, _ = engine.business(business)
    place, _ = engine.place(business, place, custom_place)
    ev = flags.evaluate(identity, place, business)
    q = engine.make_quote(amount, place, ev.enabled["basis_gap_cover"], ev.cfg, business, custom_place)
    pid = "MC-" + uuid.uuid4().hex[:8].upper()
    db.save_policy(pid, phone, language, q.terms(), q.terms_hash(), "quoted", "", identity, ev.style,
                   ev.in_experiment, channel)
    db.log_event(pid, "quoted", {"flags": ev.summary(), "channel": channel})
    return pid, q, ev


def shown(pid: str, ev: flags.Evaluation):
    flags.expose(ev)
    db.log_event(pid, "exposure", {"style": ev.style, "variant": ev.variant, "in_experiment": ev.in_experiment})


def accept(pid: str) -> str:
    """Primary metric. Returns the (test) payment URL."""
    p = db.get_policy(pid)
    if not p:
        raise HTTPException(404)
    if p["status"] == "quoted":
        flags.track("quote_accepted", p["identity"])
        db.log_event(pid, "quote_accepted", {"style": p["style"]})
        pay = channels.create_payment_link(pid, p["quote"]["total_premium"], p["phone"],
                                           f"MausamCover TEST premium {pid}")
        with db.conn() as c:
            c.execute("UPDATE policies SET pay_link=?, status='accepted' WHERE id=?", (pay["url"], pid))
        return pay["url"]
    return p["pay_link"] or f"{config.PUBLIC_BASE_URL}/pay/{pid}"


def clarify(pid: str):
    """Guardrail metric: the person didn't understand the quote."""
    p = db.get_policy(pid)
    if p and not any(e["kind"] == "asked_clarification" for e in db.events(pid, limit=200)):
        flags.track("asked_clarification", p["identity"])
        db.log_event(pid, "asked_clarification", {"style": p["style"]})


def activate(pid: str, how: str):
    p = db.get_policy(pid)
    if not p or p["status"] not in ("quoted", "accepted"):
        return
    db.set_status(pid, "active")
    premium = p["quote"]["total_premium"]
    flags.track("premium_paid", p["identity"], value=premium)
    db.log_event(pid, "premium_paid", {"how": how, "amount": premium, "style": p["style"], "test_mode": True})
    channels.send_whatsapp(p["phone"], f"Policy {pid} is active (TEST payment, simulation). We'll watch the rain at "
                                       f"{p['quote']['mela_name']} every covered {p['quote'].get('unit', 'evening')}, "
                                       f"{p['quote']['window']} IST.")


def stored_quote(p: dict) -> engine.Quote:
    return engine.Quote(**{k: v for k, v in p["quote"].items() if k != "total_premium"})


# ---------------------------------------------------------------- web (public quote page)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    resp = templates.TemplateResponse(request, "home.html", {"businesses": engine.BUSINESSES,
                                                              "markets_on": markets_on()})
    if not request.cookies.get(COOKIE):
        resp.set_cookie(COOKIE, uuid.uuid4().hex, max_age=60 * 60 * 24 * 30, samesite="lax")
    return resp


@app.post("/quote", response_class=HTMLResponse)
def web_quote(request: Request, daily_sales: int = Form(...), mela: str = Form(""), business: str = Form("mela"),
              other_place: str = Form("")):
    guard.limit_ip(request, "quote", 15, 600)
    visitor = request.cookies.get(COOKIE) or uuid.uuid4().hex
    daily_sales = max(500, min(int(daily_sales), 5_000_000))
    custom = None
    if mela == engine.OTHER:
        custom = channels.geocode(other_place)
        if not custom:
            resp = templates.TemplateResponse(request, "home.html", {
                "businesses": engine.BUSINESSES,
                "error": f"We couldn't find “{other_place[:40]}”. Try a nearby town or pick a place from the list."})
            return resp
    pid, q, ev = create_quote(identity_for("web", visitor), f"web:{visitor}", "web", "en-IN", daily_sales, mela,
                              business, custom)
    shown(pid, ev)
    resp = templates.TemplateResponse(request, "quote.html",
                                      {"pid": pid, "q": q, "copy": quotes.render(q, ev.style), "clarify": None})
    resp.set_cookie(COOKIE, visitor, max_age=60 * 60 * 24 * 30, samesite="lax")
    return resp


def _own_web_policy(pid: str, request: Request) -> dict:
    """Only the browser that got the quote can accept it or ask about it, so nobody can fire events for others."""
    guard.limit_ip(request, "act", 30, 600)
    p = db.get_policy(pid)
    if not p or p["identity"] != identity_for("web", request.cookies.get(COOKIE, "")):
        raise HTTPException(404)
    return p


@app.post("/accept/{pid}")
def web_accept(pid: str, request: Request):
    _own_web_policy(pid, request)
    return RedirectResponse(accept(pid), status_code=303)


@app.post("/ask/{pid}", response_class=HTMLResponse)
def web_ask(pid: str, request: Request):
    p = _own_web_policy(pid, request)
    clarify(pid)
    q = stored_quote(p)
    return templates.TemplateResponse(request, "quote.html", {"pid": pid, "q": q, "copy": quotes.render(q, p["style"]),
                                                              "clarify": quotes.clarify(q)})


# ---------------------------------------------------------------- Telegram / WhatsApp


def _telegram_poller():
    if not channels.telegram_enabled():
        return

    def loop():
        offset = 0
        while True:
            try:
                offset, items = channels.telegram_updates(offset)
                for form, audio in items:
                    who = form["From"]
                    if not guard.allow(f"tg:{who}", 15, 600) or not guard.allow("tg:all", 300, 3600) or \
                            (audio and not guard.allow(f"tgvoice:{who}", 3, 600)):
                        if guard.allow(f"tgwarn:{who}", 1, 600):
                            channels.send_whatsapp(who, "You're sending messages very fast. Please wait a few "
                                                        "minutes and try again.")
                        continue
                    if form.get("voice_too_long"):
                        channels.send_whatsapp(who, "Please keep voice notes under a minute.")
                        continue
                    if not form.get("callback"):
                        db.log_event(None, "chat.in", {"from": form["From"], "body": form["Body"],
                                                       "media": 1 if audio else 0, "channel": "telegram"})
                    threading.Thread(target=handle_inbound, args=(form, audio), daemon=True).start()
            except Exception as e:
                log.warning("telegram poll failed: %s", e)
                time.sleep(3)

    threading.Thread(target=loop, daemon=True).start()
    log.info("Telegram poller started")


_telegram_poller()

YES = re.compile(r"^\s*(yes|y|ok|haan|ha|han|houdu|hoon|cover me|buy)\b", re.I)
ASK = re.compile(r"(what|how|mean|samajh|artha|explain|\?)", re.I)


# Guided chat: what you do -> where -> how much -> quote. Each step is buttons; typing or a voice note works too.
CHAT: dict[str, dict] = {}  # chat -> {"business", "place"} while a quote is being set up (in memory)
PLACE_Q = {"mela": "Which mela is your stall at?", "street": "Where is your stall?", "farm": "Where is your farm?"}


def _ask_business(to: str, intro: str = ""):
    CHAT[to] = {}
    channels.send_whatsapp(to, (intro + "\n\n" if intro else "") + "What do you do? Tap one, or tell me in a "
                           "voice note (Kannada, Hindi or English).",
                           buttons=[(f"{b['emoji']} {b['label']}", f"b:{k}") for k, b in engine.BUSINESSES.items()])


def _ask_place(to: str, bkey: str):
    CHAT[to] = {"business": bkey}
    places = engine.BUSINESSES[bkey]["places"]
    channels.send_whatsapp(to, PLACE_Q[bkey], buttons=[
        *[(pl["name"] + (f" ({pl['crop']})" if pl.get("crop") else ""), f"p:{bkey}:{k}") for k, pl in places.items()],
        ("📍 Other area", f"p:{bkey}:{engine.OTHER}")])


def _ask_amount(to: str, bkey: str, pkey: str, custom: dict | None = None):
    CHAT[to] = {"business": bkey, "place": pkey, **({"custom": custom} if custom else {})}
    b = engine.BUSINESSES[bkey]
    channels.send_whatsapp(to, f"{b['amount_q']} Tap one, or type the amount in rupees.",
                           buttons=[(quotes.inr(n), f"a:{bkey}:{pkey}:{n}") for n in b["amount_presets"]])


def _send_quote(to: str, identity: str, channel: str, language: str, amount: int, bkey: str, pkey: str):
    custom = CHAT.pop(to, {}).get("custom")
    if pkey == engine.OTHER and not custom:  # lost the typed place (e.g. after a restart): ask again
        return _ask_place(to, bkey)
    pid, q, ev = create_quote(identity, to, channel, language, max(500, min(int(amount), 5_000_000)), pkey, bkey,
                              custom)
    msg = quotes.as_text(q, ev.style)
    if sarvam.enabled() and language != "en-IN":
        try:
            msg = sarvam.translate(msg, language)
        except Exception as e:
            log.warning("translate failed: %s", e)
    channels.send_whatsapp(to, msg, buttons=[("✅ Cover me", f"accept:{pid}"),
                                             ("❓ What does this mean?", f"ask:{pid}")])
    shown(pid, ev)
    if ev.enabled["voice_reply"] and sarvam.enabled():
        try:
            wav = sarvam.tts(msg, language)
            (config.MEDIA_DIR / f"{pid}.wav").write_bytes(wav)
            channels.send_whatsapp(to, "", f"{config.PUBLIC_BASE_URL}/media/{pid}.wav")
        except Exception as e:
            log.warning("tts failed: %s", e)


def _amount_in(text: str) -> int | None:
    t = text.lower().replace(",", "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*(lakh|lac|l\b|k\b|thousand|hazaar|hajar|sāvira|saavira)?", t)
    if not m:
        return None
    n = float(m.group(1)) * {"lakh": 1e5, "lac": 1e5, "l": 1e5, "k": 1e3, "thousand": 1e3, "hazaar": 1e3,
                              "hajar": 1e3, "sāvira": 1e3, "saavira": 1e3}.get(m.group(2) or "", 1)
    return int(n) if n >= 100 else None


def handle_inbound(form: dict, audio: tuple[bytes, str] | None = None):
    to = form.get("From", "whatsapp:demo")
    channel = "telegram" if to.startswith("telegram:") else "whatsapp"
    identity = identity_for(channel, to)
    text = (form.get("Body") or "").strip()
    language = "en-IN"
    try:
        cb = form.get("callback") or ""
        if cb.startswith(("accept:", "ask:")):
            kind, pid = cb.split(":", 1)
            p = db.get_policy(pid)
            if not p or p["identity"] != identity:
                return
            return _chat_accept(to, pid) if kind == "accept" else _chat_ask(to, pid)
        parts = cb.split(":")
        if parts[0] == "b" and len(parts) == 2 and parts[1] in engine.BUSINESSES:
            return _ask_place(to, parts[1])
        if parts[0] == "p" and len(parts) == 3 and parts[1] in engine.BUSINESSES:
            if parts[2] == engine.OTHER:
                CHAT[to] = {"business": parts[1], "await_place": True}
                return channels.send_whatsapp(to, "Type the name of your area, town or village.")
            return _ask_amount(to, parts[1], engine.place(parts[1], parts[2])[0])
        if parts[0] == "a" and len(parts) == 4 and parts[1] in engine.BUSINESSES and parts[3].isdigit():
            if parts[2] == engine.OTHER and CHAT.get(to, {}).get("place") != engine.OTHER:
                return _ask_place(to, parts[1])
            return _send_quote(to, identity, channel, language, int(parts[3]), parts[1], parts[2])
        if cb:
            return
        if text.lower() in ("/start", "start", "hi", "hello", "namaskara", "namaste"):
            return _ask_business(to, "Namaskara! I'm MausamCover (hackathon demo): rain cover that pays "
                                     "automatically when a heavy downpour ruins your day.")

        last = db.latest_policy(identity)
        if last and last["status"] == "quoted" and text and to not in CHAT:
            if YES.match(text):
                return _chat_accept(to, last["id"])
            if ASK.search(text) and not re.search(r"\d{3,}", text):
                return _chat_ask(to, last["id"])

        ev0 = flags.evaluate(identity, "", "mela")
        if audio:
            if not ev0.enabled["voice_intake"]:
                channels.send_whatsapp(to, "Voice notes are paused right now, please type your message.")
                return
            if sarvam.enabled():
                stt = sarvam.transcribe(*audio)
                text, language = stt["text"], stt["language"]
                db.log_event(None, "sarvam.stt", {"from": to, **stt})
                channels.send_whatsapp(to, f"(heard: {text})")

        state = CHAT.get(to, {})
        if state.get("await_place") and text:  # answering "type your area"
            geo = channels.geocode(text)
            if not geo:
                return channels.send_whatsapp(to, f"I couldn't find “{text[:40]}”. Try a nearby town name.")
            channels.send_whatsapp(to, f"📍 {geo['name']}")
            return _ask_amount(to, state["business"], engine.OTHER, geo)
        amount = _amount_in(text)
        if state.get("business") and state.get("place") and amount:  # answered the "how much?" step by typing
            return _send_quote(to, identity, channel, language, amount, state["business"], state["place"])


        fields = sarvam.extract(text) if sarvam.enabled() and text else {}
        bkey = fields.get("business") if fields.get("business") in engine.BUSINESSES else state.get("business")
        pkey = fields.get("place") or state.get("place")
        if bkey and pkey not in engine.BUSINESSES[bkey]["places"]:
            pkey = None
        amount = fields.get("amount_inr") or amount
        if not bkey:
            return _ask_business(to)
        if not pkey:
            return _ask_place(to, bkey)
        if not amount:
            return _ask_amount(to, bkey, pkey)
        return _send_quote(to, identity, channel, language, int(amount), bkey, pkey)
    except Exception as e:
        log.exception("inbound failed")
        db.log_event(None, "error", {"from": to, "error": str(e)[:300]})
        channels.send_whatsapp(to, "Sorry, something went wrong. Please try again.")


def _chat_accept(to: str, pid: str):
    url = accept(pid)
    channels.send_whatsapp(to, f"Great. Pay here to start your cover (TEST payment, no real money):\n{url}")


def _chat_ask(to: str, pid: str):
    clarify(pid)
    channels.send_whatsapp(to, quotes.clarify(stored_quote(db.get_policy(pid))),
                           buttons=[("✅ Cover me", f"accept:{pid}")])


@app.post("/whatsapp")
async def whatsapp_webhook(request: Request, bg: BackgroundTasks):
    form = dict(await request.form())
    if not guard.twilio_valid(f"{config.PUBLIC_BASE_URL}/whatsapp", form, request.headers.get("X-Twilio-Signature", "")):
        raise HTTPException(403, "bad signature")
    db.log_event(None, "chat.in", {"from": form.get("From"), "body": form.get("Body"), "channel": "whatsapp"})
    audio = None
    if int(form.get("NumMedia", 0) or 0) > 0 and "audio" in form.get("MediaContentType0", ""):
        audio = (channels.download_media(form["MediaUrl0"]), form["MediaContentType0"])
    bg.add_task(handle_inbound, form, audio)
    return Response('<?xml version="1.0" encoding="UTF-8"?><Response></Response>', media_type="application/xml")


# ---------------------------------------------------------------- payments (Razorpay TEST mode)


@app.get("/pay/{pid}", response_class=HTMLResponse)
def simulated_pay_page(pid: str, request: Request):
    p = db.get_policy(pid)
    if not p:
        raise HTTPException(404)
    return templates.TemplateResponse(request, "pay.html", {"p": p, "simulated": not channels.razorpay_enabled()})


@app.post("/pay/{pid}")
def simulated_pay(pid: str, request: Request):
    """Fallback for running without Razorpay keys. With keys set, only a signed Razorpay callback activates."""
    if channels.razorpay_enabled():
        raise HTTPException(403, "Payments go through Razorpay (test mode).")
    guard.limit_ip(request, "act", 30, 600)
    activate(pid, "simulated UPI (no Razorpay keys)")
    return RedirectResponse(f"/pay/{pid}", status_code=303)


@app.get("/paid/{pid}", response_class=HTMLResponse)
def razorpay_callback(pid: str, request: Request):
    qp = request.query_params
    payload = "|".join([qp.get("razorpay_payment_link_id", ""), qp.get("razorpay_payment_link_reference_id", ""),
                        qp.get("razorpay_payment_link_status", ""), qp.get("razorpay_payment_id", "")])
    sig = hmac.new(config.RAZORPAY_KEY_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if config.RAZORPAY_KEY_SECRET and hmac.compare_digest(sig, qp.get("razorpay_signature", "")) \
            and qp.get("razorpay_payment_link_status") == "paid":
        activate(pid, "razorpay test (callback)")
    return templates.TemplateResponse(request, "pay.html", {"p": db.get_policy(pid),
                                                            "simulated": not channels.razorpay_enabled()})


@app.post("/razorpay/webhook")
async def razorpay_webhook(request: Request):
    body = await request.body()
    if not channels.verify_razorpay_webhook(body, request.headers.get("X-Razorpay-Signature", "")):
        raise HTTPException(400, "bad signature")
    j = await request.json()
    if j.get("event") == "payment_link.paid":
        ref = j["payload"]["payment_link"]["entity"].get("reference_id")
        if ref:
            activate(ref, "razorpay test (webhook)")
    return {"ok": True}


# ---------------------------------------------------------------- settlement scenarios (demo)


@app.post("/ops/scenario/{pid}/{scenario}", dependencies=[Depends(guard.require_ops)])
def ops_scenario(pid: str, scenario: str):
    p = db.get_policy(pid)
    if not p or p["status"] != "active" or scenario not in engine.SCENARIOS:
        raise HTTPException(400, "policy must be active; scenario A/B/C")
    q = stored_quote(p)
    s = engine.settle(q, scenario)
    db.log_event(pid, "settled", {"scenario": scenario, "layer1_paid": s.layer1_paid,
                                  "layer2_paid": s.layer2_paid, "explanation": s.explanation})
    db.set_status(pid, "settled")
    channels.send_whatsapp(p["phone"], f"{s.explanation}\nSimulated payout: {quotes.inr(s.total_paid)} "
                                       "(no real money moves).")
    return RedirectResponse("/ops", status_code=303)


@app.post("/ops/activate/{pid}", dependencies=[Depends(guard.require_ops)])
def ops_activate(pid: str):
    activate(pid, "operator (simulated payment)")
    return RedirectResponse("/ops", status_code=303)


# ---------------------------------------------------------------- play-money rain markets (testnet)


def markets_on() -> bool:
    """Flagsmith `prediction_market` (environment-level kill switch) and a deployed contract."""
    return market.enabled() and flags.env_enabled("prediction_market")


def _market_gate():
    if not markets_on():
        raise HTTPException(404, "Rain markets are switched off right now.")


def tg_user(request: Request) -> dict | None:
    """The logged-in Telegram user (signed cookie), or None."""
    return tglogin.read_cookie(request.cookies.get(tglogin.COOKIE))


def _trader(request: Request) -> tuple[dict | None, str | None]:
    """(telegram user, market identity). The identity is the same one the bot uses for that person."""
    _market_gate()
    u = tg_user(request)
    return u, (identity_for("telegram", f"telegram:{u['id']}") if u else None)


def _login_ctx(request: Request, next_path: str) -> dict:
    return {"tg": tg_user(request), "tg_bot": config.TELEGRAM_BOT_USERNAME,
            "tg_auth_url": f"{config.PUBLIC_BASE_URL}/auth/telegram?next={next_path}"}


@app.get("/auth/telegram")
def auth_telegram(request: Request):
    guard.limit_ip(request, "login", 20, 600)
    user = tglogin.verify(dict(request.query_params))
    nxt = request.query_params.get("next", "/markets")
    nxt = nxt if nxt.startswith("/") and not nxt.startswith("//") else "/markets"
    if not user:
        return RedirectResponse("/markets?err=Telegram+login+failed,+please+try+again", status_code=303)
    resp = RedirectResponse(nxt, status_code=303)
    resp.set_cookie(tglogin.COOKIE, tglogin.make_cookie(user), max_age=tglogin.MAX_AGE, httponly=True,
                    secure=config.PUBLIC_BASE_URL.startswith("https"), samesite="lax")
    db.log_event(None, "market.login", {"user": identity_for("telegram", f"telegram:{user['id']}")})
    return resp


@app.get("/auth/logout")
def auth_logout():
    resp = RedirectResponse("/markets", status_code=303)
    resp.delete_cookie(tglogin.COOKIE)
    return resp


def _chart(points: list[tuple[float, float]], w: int = 640, h: int = 200) -> dict:
    """Step chart of the YES price as SVG path data (0..100% on the y axis)."""
    if len(points) < 2:
        return {}
    t0, t1 = points[0][0], max(points[-1][0], points[0][0] + 1)
    xy = [((t - t0) / (t1 - t0) * w, h - p * h) for t, p in points]
    d = f"M{xy[0][0]:.1f},{xy[0][1]:.1f}"
    for (x, y), (_, py) in zip(xy[1:], xy):
        d += f" L{x:.1f},{py:.1f} L{x:.1f},{y:.1f}"
    return {"line": d, "area": d + f" L{w},{h} L0,{h} Z", "w": w, "h": h, "last_y": xy[-1][1]}


@app.get("/markets", response_class=HTMLResponse)
def markets_page(request: Request):
    _, who = _trader(request)
    ms = market.markets()
    for m in ms:
        m["chart"] = _chart(market.history(m["id"]), 160, 40)
    return templates.TemplateResponse(request, "markets.html", {
        "markets": ms, "acct": market.account(who) if who else None, "contract_url": market.contract_url(),
        "err": request.query_params.get("err"), **_login_ctx(request, "/markets")})


@app.get("/markets/{mid}", response_class=HTMLResponse)
def market_page(mid: int, request: Request):
    _, who = _trader(request)
    m = market.market(mid)
    if not m:
        raise HTTPException(404)
    acct = market.account(who) if who else None
    recent = [{**t, "url": market.tx_url(t["tx"])} for t in db.trades(market_id=mid)[-12:]][::-1]
    return templates.TemplateResponse(request, "market.html", {
        "m": m, "chart": _chart(market.history(mid)), "acct": acct, "pos": (acct or {}).get("positions", {}).get(mid),
        "recent": recent, "ok": request.query_params.get("ok"), "err": request.query_params.get("err"),
        "side": request.query_params.get("side", "yes"), "contract_url": market.contract_url(),
        "tx_url": market.tx_url, "gas_ok": market.gas_ok(), **_login_ctx(request, f"/markets/{mid}")})


@app.get("/markets/{mid}/quote")
def market_quote(mid: int, request: Request, side: str = "yes", credits: float = 0, action: str = "buy"):
    _market_gate()
    guard.limit_ip(request, "mquote", 120, 600)
    m = market.market(mid)
    if not m or not m["open"] or credits <= 0:
        return {"shares": 0}
    if action == "sell":
        return {"credits": round(market.quote_sell(mid, side == "yes", min(credits, 1e9)), 2)}
    shares = market.quote_buy(mid, side == "yes", min(credits, 1000))
    return {"shares": round(shares, 2), "avg": round(credits / shares, 3) if shares else None,
            "payout": round(shares, 2), "profit": round(shares - credits, 2)}


@app.post("/markets/{mid}/trade")
def market_trade(mid: int, request: Request, side: str = Form("yes"), action: str = Form("buy"),
                 amount: float = Form(0)):
    _, who = _trader(request)
    if not who:
        return RedirectResponse(f"/markets/{mid}?err=Log+in+with+Telegram+to+trade", status_code=303)
    guard.limit_ip(request, "mtrade", 30, 600)
    if not market.gas_ok():
        return RedirectResponse(f"/markets/{mid}?err=Trading+is+paused:+the+testnet+gas+wallet+needs+a+top-up",
                                status_code=303)
    if not guard.allow(f"mtrade:{who}", config.MARKET_TRADES_PER_USER_DAY, 86400):
        return RedirectResponse(f"/markets/{mid}?err=Daily+trade+limit+reached+for+your+account", status_code=303)
    if not guard.allow("mtrade:all", config.MARKET_TRADES_PER_DAY, 86400):
        return RedirectResponse(f"/markets/{mid}?err=Trading+is+paused+for+today+(gas+budget)", status_code=303)
    yes = side == "yes"
    try:
        if action == "sell":
            pos = market.account(who)["positions"].get(mid, {})
            shares = min(float(amount), pos.get("yes" if yes else "no", 0))
            r = market.sell(who, mid, yes, shares)
            msg = f"Sold {r['shares']:.2f} {side.upper()} for {r['credits']:.2f} credits"
        else:
            if not 1 <= amount <= 1000:
                raise market.TradeError("enter 1 to 1,000 credits")
            r = market.buy(who, mid, yes, float(amount))
            msg = f"Bought {r['shares']:.2f} {side.upper()} for {r['credits']:.0f} credits"
        db.log_event(None, "market.trade", {"market": mid, "side": side, "action": action, "tx": r["tx"]})
        return RedirectResponse(f"/markets/{mid}?side={side}&ok={r['tx']}&msg={msg}", status_code=303)
    except market.TradeError as e:
        return RedirectResponse(f"/markets/{mid}?side={side}&err={str(e).capitalize()}", status_code=303)
    except Exception as e:
        log.exception("trade failed")
        return RedirectResponse(f"/markets/{mid}?side={side}&err=The+testnet+is+slow+right+now,+try+again "
                                f"({e.__class__.__name__})", status_code=303)


@app.get("/portfolio", response_class=HTMLResponse)
def portfolio_page(request: Request):
    _, who = _trader(request)
    acct = market.account(who) if who else {"credits": 1000.0, "positions": {}, "granted": False}
    rows = []
    for mid, p in acct["positions"].items():
        m = market.market(mid)
        if not m:
            continue
        value = p["yes"] * (1.0 if m["outcome"] == "yes" else 0.0 if m["outcome"] == "no" else m["yes_price"]) + \
            p["no"] * (1.0 if m["outcome"] == "no" else 0.0 if m["outcome"] == "yes" else 1 - m["yes_price"])
        rows.append({"m": m, "p": p, "value": value})
    mine = [{**t, "url": market.tx_url(t["tx"])} for t in db.trades(identity=who)][::-1] if who else []
    return templates.TemplateResponse(request, "portfolio.html", {
        "acct": acct, "rows": rows, "trades": mine, "collected": request.query_params.get("collected"),
        **_login_ctx(request, "/portfolio")})


@app.post("/portfolio/collect")
def portfolio_collect(request: Request):
    _, who = _trader(request)
    if not who:
        return RedirectResponse("/portfolio", status_code=303)
    guard.limit_ip(request, "mtrade", 30, 600)
    done = market.redeem_all(who)
    return RedirectResponse(f"/portfolio?collected={sum(d['payout'] for d in done):.2f}", status_code=303)


# ---------------------------------------------------------------- operator console


def console_ctx(request: Request) -> dict:
    include_sim = request.query_params.get("sim", "1") == "1"
    ev = flags.evaluate("ops-console", "commercial-street", "mela")
    return {
        "tally": db.tally(include_sim, config.EXPERIMENT_SINCE), "include_sim": include_sim,
        "business_labels": {k: f"{b['emoji']} {b['label']}" for k, b in engine.BUSINESSES.items()},
        "sarvam_used": guard.sarvam_used(), "sarvam_cap": config.SARVAM_DAILY_CAP,
        "policies": db.list_policies(), "events": db.events(limit=80), "scenarios": engine.SCENARIOS,
        "experiment_url": config.FLAGSMITH_EXPERIMENT_URL, "flags_console": ev.summary(),
        "integrations": {
            "Flagsmith (flags + events)": bool(config.FLAGSMITH_ENV_KEY), "Sarvam AI": sarvam.enabled(),
            "Telegram": channels.telegram_enabled(), "Razorpay (test)": channels.razorpay_enabled(),
        },
    }


@app.get("/ops", response_class=HTMLResponse, dependencies=[Depends(guard.require_ops)])
def console(request: Request):
    return templates.TemplateResponse(request, "ops.html", console_ctx(request))


@app.get("/ops/live", response_class=HTMLResponse, dependencies=[Depends(guard.require_ops)])
def console_live(request: Request):
    return templates.TemplateResponse(request, "_ops_live.html", console_ctx(request))


@app.get("/healthz")
def healthz():
    return {"ok": True}
