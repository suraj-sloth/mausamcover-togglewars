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

from . import channels, config, db, engine, flags, guard, quotes, sarvam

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
db.init()

COOKIE = "mc_id"


def identity_for(channel: str, raw: str) -> str:
    """Stable Flagsmith identity per person. Phone numbers / chat ids are hashed, never sent to Flagsmith."""
    if channel == "web":
        return f"web-{raw}"
    return f"{channel[:2]}-" + hashlib.sha256(raw.encode()).hexdigest()[:16]


# ---------------------------------------------------------------- quoting (shared by web + chat)


def create_quote(identity: str, phone: str, channel: str, language: str, daily_sales: int, mela: str):
    """Evaluate flags once, price the quote, store it. Exposure is recorded by the caller when it is shown."""
    ev = flags.evaluate(identity, mela)
    q = engine.make_quote(daily_sales, mela, ev.enabled["basis_gap_cover"], ev.cfg)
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
                                       f"{p['quote']['mela_name']} every evening, 4 to 10 PM.")


# ---------------------------------------------------------------- web (public quote page)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    resp = templates.TemplateResponse(request, "home.html", {"melas": engine.MELAS})
    if not request.cookies.get(COOKIE):
        resp.set_cookie(COOKIE, uuid.uuid4().hex, max_age=60 * 60 * 24 * 30, samesite="lax")
    return resp


@app.post("/quote", response_class=HTMLResponse)
def web_quote(request: Request, daily_sales: int = Form(...), mela: str = Form("commercial-street")):
    guard.limit_ip(request, "quote", 15, 600)
    visitor = request.cookies.get(COOKIE) or uuid.uuid4().hex
    daily_sales = max(500, min(int(daily_sales), 500000))
    pid, q, ev = create_quote(identity_for("web", visitor), f"web:{visitor}", "web", "en-IN", daily_sales, mela)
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
    q = engine.Quote(**{k: v for k, v in p["quote"].items() if k != "total_premium"})
    return templates.TemplateResponse(request, "quote.html", {"pid": pid, "q": q, "copy": quotes.render(q, p["style"]),
                                                              "clarify": quotes.CLARIFY})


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
                    if form["Body"].strip() == "/start":
                        channels.send_whatsapp(form["From"], "Namaskara! I'm MausamCover (hackathon demo). Tell me "
                                               "which mela your stall is at and how much you sell on a festive "
                                               "evening. A voice note in Kannada or Hindi works too.")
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

        last = db.latest_policy(identity)
        if last and last["status"] == "quoted" and text:
            if YES.match(text):
                return _chat_accept(to, last["id"])
            if ASK.search(text) and not re.search(r"\d{3,}", text):
                return _chat_ask(to, last["id"])

        ev0 = flags.evaluate(identity, "commercial-street")
        if audio:
            if not ev0.enabled["voice_intake"]:
                channels.send_whatsapp(to, "Voice notes are paused right now, please type your message.")
                return
            if sarvam.enabled():
                stt = sarvam.transcribe(*audio)
                text, language = stt["text"], stt["language"]
                db.log_event(None, "sarvam.stt", {"from": to, **stt})
                channels.send_whatsapp(to, f"(heard: {text})")

        fields = sarvam.extract(text) if sarvam.enabled() else {}
        if not fields.get("daily_sales_inr"):
            m = re.search(r"(\d[\d,]{2,})", text)
            fields["daily_sales_inr"] = int(m.group(1).replace(",", "")) if m else None
        if not fields.get("daily_sales_inr"):
            channels.send_whatsapp(to, "Which mela is your stall at, and how much do you usually sell on a festive "
                                       "evening (in rupees)? You can send a voice note.")
            return

        pid, q, ev = create_quote(identity, to, channel, language, int(fields["daily_sales_inr"]),
                                  fields.get("mela") or "commercial-street")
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
    except Exception as e:
        log.exception("inbound failed")
        db.log_event(None, "error", {"from": to, "error": str(e)[:300]})
        channels.send_whatsapp(to, "Sorry, something went wrong. Please try again.")


def _chat_accept(to: str, pid: str):
    url = accept(pid)
    channels.send_whatsapp(to, f"Great. Pay here to start your cover (TEST payment, no real money):\n{url}")


def _chat_ask(to: str, pid: str):
    clarify(pid)
    channels.send_whatsapp(to, quotes.CLARIFY, buttons=[("✅ Cover me", f"accept:{pid}")])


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
    q = engine.Quote(**{k: v for k, v in p["quote"].items() if k != "total_premium"})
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


# ---------------------------------------------------------------- operator console


def console_ctx(request: Request) -> dict:
    include_sim = request.query_params.get("sim", "1") == "1"
    ev = flags.evaluate("ops-console", "commercial-street")
    return {
        "tally": db.tally(include_sim), "include_sim": include_sim,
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
