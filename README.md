# MausamCover: does a story sell rain cover better than policy terms?

**Try it:** [sloththin2.tail787363.ts.net](https://sloththin2.tail787363.ts.net) (quote page) · Telegram bot [@mausamcover_bot](https://t.me/mausamcover_bot)
**Toggle Wars, Track 01: Test Something Real.** One A/B test, run with Flagsmith Experimentation.

> **Hackathon simulation.** Not insurance and not a licensed product. Payments use Razorpay **test mode**, and no real money moves.

## The problem

A Diwali-mela stall owner can earn a big share of their year in one festive week, and one heavy evening downpour
can wipe it out. Parametric rain cover pays out automatically when a weather trigger fires, so it fits them well.
But it is usually sold the way insurers think: *trigger ≥ 15 mm, window 16:00–22:00, premium ₹5,430*. Most
first-time buyers at a mela don't think in millimetres of rain. If the offer doesn't land, people who need the
cover don't take it.

## The experiment

| | |
|---|---|
| **Hypothesis** | Stall owners shown the **same offer told as the evening they fear** ("Diwali Saturday, 7 PM, the sky opens, the street empties…") accept cover more often than those shown the **policy terms**, without asking for clarification more often. |
| **Flag** | `quote_style`, a multivariate flag. `control` = policy terms; variant key `story` = bad-evening story. 50/50 split, 100% of identities enrolled. |
| **Fair test** | Both arms get the **same price, the same cover and the same numbers**, on the same page layout with the same button. Only the wording changes ([app/quotes.py](app/quotes.py)). Translations (Kannada/Hindi via Sarvam) are prompted to stay faithful, so they can't blur the arms. |
| **Exposure** | Recorded when the quote is **actually shown** (web page render or Telegram message sent), not when flags are fetched. |
| **Primary metric** | `quote_accepted`: the owner taps **Cover me**. It fires early in the visit, which suits a 4-day test. |
| **Secondary** | `premium_paid`: completes the test UPI payment (value = premium in ₹). |
| **Guardrail** | `asked_clarification`: taps **What does this mean?** We want this to go *down*. A story that confuses people isn't a win. |
| **Identity** | One per person, shared by flags, exposures and conversions: `web-<cookie>`, or `te-<sha256(chat id)>` on Telegram. Raw phone numbers and chat ids never reach Flagsmith. |

### Results

_To be filled in from the Flagsmith results page before submission: lift, credible interval and win probability for
each metric, real and simulated traffic shown separately._

## How Flagsmith is used

1. **Experimentation (the core):** the `quote_style` flag serves the arm. The Python SDK, with `enable_events=True`,
   sends `$flag_exposure` at display time and the three conversion events. Flagsmith's Bayesian engine reports the
   win probability. [scripts/setup_flagsmith.sh](scripts/setup_flagsmith.sh) creates the flag, its keyed variant,
   the 3 metrics and the experiment with the Flagsmith CLI, so the setup can be reproduced.
2. **Ship the winner with the same flag:** when the experiment ends, set `quote_style`'s value to the winning arm,
   with no redeploy.
3. **Segment rollout:** `basis_gap_cover` (a second layer that pays when the whole mela's sales crash even if the
   rain gauge misses) is on only for the `pilot-mela` segment (trait `mela = commercial-street`). Randomisation is
   per identity, so it is balanced across arms.
4. **Live pricing config:** `rain_threshold_mm` and `market_loading` are remote-config values read at quote time.
5. **Kill switches:** `voice_intake` and `voice_reply` control Sarvam speech-to-text and text-to-speech.

Code: [app/flags.py](app/flags.py) (evaluate once, `expose()` at display, `track()` for conversions) and
[app/main.py](app/main.py) (where each event fires).

## Traffic

- **Real:** the public quote page (`/`) and [@mausamcover_bot](https://t.me/mausamcover_bot), shared with stall
  owners, friends and communities. On `/ops`, real traffic is shown separately from simulated traffic.
- **Simulated panel:** [scripts/simulate_traffic.py](scripts/simulate_traffic.py). Each synthetic visitor is a new
  Flagsmith identity, so **Flagsmith picks the arm**. The visitor gets a persona (goods sold, schooling, reading
  language, past insurance experience, cash cushion, rain memories), and Sarvam's chat model, playing that persona,
  **reads the exact quote text that arm renders** and decides ACCEPT / ASK / IGNORE, then PAY / LEAVE. Nothing in
  the script knows which arm "should" win. `--mode heuristic` ignores the text completely and only tests the
  event plumbing.

## Run it

```sh
uv sync
cp .env.example .env            # FLAGSMITH_ENV_KEY at minimum; other keys are optional
# Flagsmith (once): CLI v2, project + environment with a warehouse connected
brew install Flagsmith/tap/flagsmith && flagsmith login
flagsmith init --project <project> --environment <client-side env key>
./scripts/setup_flagsmith.sh                 # flag, variant, metrics, experiment
./scripts/setup_flagsmith.sh start <experiment id>

uv run uvicorn app.main:app --host 0.0.0.0 --port 8080
open http://localhost:8080        # public quote page
open http://localhost:8080/ops    # experiment tally, chat, policies

uv run python scripts/simulate_traffic.py --n 200      # synthetic panel
./scripts/setup_flagsmith.sh results <experiment id>   # refresh + read results
uv run python scripts/check_integrations.py            # checks every key, prints no secrets
```

**Hosting:** the live demo runs on a 2 GB RAM / 8 GB eMMC x86 thin client (Debian 12, about 80 MB of RAM in use) as a
systemd user service, published over HTTPS with Tailscale Funnel. See [deploy/install.sh](deploy/install.sh).

Telegram works by long polling, so no webhook is needed. Set `TELEGRAM_BOT_TOKEN` and the bot is live while the
server runs. Set `PUBLIC_BASE_URL` (e.g. an ngrok URL) so payment links work from a phone.

## Layout

```
app/quotes.py     the two arms (same numbers, different framing)
app/flags.py      Flagsmith: evaluate, expose at display, track conversions
app/main.py       web quote page, Telegram bot, test payments, /ops console
app/engine.py     pricing (rain cover + basis-gap cover priced by a simulated LMSR market), settlement scenarios
app/sarvam.py     speech-to-text, field extraction, faithful translation, text-to-speech
scripts/          Flagsmith setup (CLI), traffic simulator, integration check
deploy/           systemd user service + Tailscale Funnel setup for a small Linux box
```

## Abuse protection

The demo is public, so nobody should be able to burn API credits or put fake events into the experiment
([app/guard.py](app/guard.py)):
- `/ops` is behind a password, and only the browser or chat that received a quote can accept it or ask about it.
- Payments count only through a signed Razorpay (test) callback or webhook. WhatsApp webhooks need a valid Twilio signature.
- Rate limits per IP (quotes, actions) and per Telegram chat (messages, voice notes up to 60 s), plus a daily cap on Sarvam calls.
- A repeated "What does this mean?" on the same quote counts once.

## Limits (honest)

- The prices and the sales index are synthetic. A real product needs a licensed insurer and IRDAI review.
- A simulated panel is not a market. It shows how copy *reads* to varied personas, and the real-traffic numbers are
  reported separately for that reason.
