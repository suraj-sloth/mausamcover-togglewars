# MausamCover: does a story sell rain cover better than policy terms?

**Try it:** [sloththin2.tail787363.ts.net](https://sloththin2.tail787363.ts.net) (quote page) · Telegram bot [@mausamcover_bot](https://t.me/mausamcover_bot)
**Toggle Wars, Track 01: Test Something Real.** One A/B test, run with Flagsmith Experimentation.

> **Hackathon simulation.** Not insurance and not a licensed product. Payments use Razorpay **test mode**, and no real money moves.

## The problem

People in informal work can lose a big part of their income to one heavy downpour on the wrong day:
- a **Diwali-mela stall owner** earns much of their year in one festive week, and one rainy evening empties the street;
- a **street-food vendor** lives on weekend nights, and monsoon rain sends everyone home;
- a **farmer at harvest** can watch a season's work rot in the field after one unseasonal storm.

Parametric rain cover fits them well: it pays automatically when a weather trigger fires, with no claim form or
field survey. But it is usually sold the way insurers think: *trigger ≥ 15 mm, window 16:00–22:00, premium ₹5,430*.
Most first-time buyers don't think in millimetres of rain. If the offer doesn't land, people who need the cover
don't take it.

## The experiment

| | |
|---|---|
| **Hypothesis** | People shown the **same offer told as the bad day they already fear** ("Diwali Saturday, 7 PM, the sky opens…", "the rain comes down at 8 and nobody stops to eat", "an unseasonal storm hits just as picking starts") accept cover more often than people shown the **policy terms**, without asking for clarification more often. |
| **Who** | Three business types, each with its own covered period, rain window and trigger: festive mela stall (7 evenings), street food / weekend market (8 nights), farmer at harvest (14 days). Business type is a Flagsmith **trait**, so results can be split by it. |
| **Flag** | `quote_style`, a multivariate flag. `control` = policy terms; variant key `story` = bad-day story. 50/50 split, 100% of identities enrolled. |
| **Fair test** | Both arms get the **same price, the same cover and the same numbers**, on the same page layout with the same button. Only the wording changes ([app/quotes.py](app/quotes.py)). Translations (Kannada/Hindi via Sarvam) are prompted to stay faithful, so they can't blur the arms. |
| **Exposure** | Recorded when the quote is **actually shown** (web page render or Telegram message sent), not when flags are fetched. |
| **Primary metric** | `quote_accepted`: the person taps **Cover me**. It fires early in the visit, which suits a short test. |
| **Secondary** | `premium_paid`: completes the Razorpay test-mode UPI payment (value = premium in ₹). |
| **Guardrail** | `asked_clarification`: taps **What does this mean?** We want this to go *down*. A story that confuses people isn't a win. Counted once per quote. |
| **Identity** | One per person, shared by flags, exposures and conversions: `web-<cookie>`, or `te-<sha256(chat id)>` on Telegram. Raw phone numbers and chat ids never reach Flagsmith. |
| **Experiments** | **v3 (id 1826)** is the experiment reported below: all three business types. 622 (festive stalls only) tested the event plumbing; 1810 was spoiled by Sarvam rate limits. Both were completed serving `control`. |

### Results

**Experiment v3 (Flagsmith id 1826), 400 simulated visitors** (190 policy terms, 210 story), Sun 29 Nov 2026.
Numbers from Flagsmith's Bayesian results (relative lift of story over policy terms, 95% credible interval):

| Metric | Policy terms | Story | Lift | 95% interval | Chance story is better |
|---|---|---|---|---|---|
| **`quote_accepted`** (primary) | 49.5% (94/190) | 56.2% (118/210) | **+13.6%** | −7.7% to +34.9% | **89.4%** |
| `premium_paid` (secondary) | 15.8% (30/190) | 17.1% (36/210) | +8.6% | −40% to +57% | 63.6% |
| **`asked_clarification`** (guardrail, lower is better) | 57.4% (109/190) | 41.4% (87/210) | **−27.8%** | −42% to −13% | **99.99%** |

By business type (local `/ops` mirror, accepted / shown):

| Business | Policy terms | Story |
|---|---|---|
| 🪔 Festive mela stall | 48% (32/67) | 62% (42/68) |
| 🍢 Street food / weekend market | 29% (16/56) | 32% (21/66) |
| 🌾 Farmer at harvest | 69% (46/67) | 72% (55/76) |

**What it says:**
- **The guardrail result is clear:** people shown the story asked "What does this mean?" about a quarter less often.
  The story is easier to understand, which is the mechanism the hypothesis is about.
- **Acceptance leans towards the story (89% chance it's better) but isn't conclusive.** The interval still includes
  zero, and payment shows no clear difference. By our own bar (95%), we would **not ship on acceptance alone yet**.
- The story helped most for mela stalls and barely moved street-food vendors.

**Decision: the experiment keeps running.** The guardrail is decisive and acceptance leans towards the story, but
the primary metric is below 95% and the evidence so far comes from a simulated panel. We keep collecting real traffic
in v3; when acceptance clears 95% (or real traffic contradicts the panel), completing the experiment with the
winning variant ships it to everyone through the same `quote_style` flag, with no redeploy
(`./scripts/setup_flagsmith.sh complete 1826 variant`).

**Caveats:**
- **This is a simulated panel, not a market.** Each visitor is Sarvam's chat model playing a persona and reading
  the exact text its arm renders (see Traffic). It shows how the copy reads to varied personas; it is not evidence
  of how real people behave.
- **Real traffic in v3 so far: 4 quotes, all from recording the demo video** (2 on Telegram, story; 2 on the web,
  policy terms). They're counted separately on `/ops` and aren't evidence either way.
- To confirm the acceptance lift with real people at this effect size, we'd need roughly 700 per arm: about a week
  at one mela.
- Earlier experiments: 622 (event plumbing, 20 synthetic visitors) and 1810 (a panel run where Sarvam rate limits
  broke ~300 visits after exposure was sent; completed and replaced by v3). Both were completed serving `control`.

## How Flagsmith is used

1. **Experimentation (the core):** the `quote_style` flag serves the arm, per identity, with traits `business`
   and `place`. The Python SDK, with `enable_events=True`,
   sends `$flag_exposure` at display time and the three conversion events. Flagsmith's Bayesian engine reports the
   win probability. [scripts/setup_flagsmith.sh](scripts/setup_flagsmith.sh) creates the flag, its keyed variant,
   the 3 metrics and the experiment with the Flagsmith CLI, so the setup can be reproduced; `complete` ends it and
   picks what the flag serves.
2. **Ship the winner with the same flag:** completing the experiment with the winning variant makes `quote_style`
   serve it to everyone, with no redeploy.
3. **Segment rollout:** `basis_gap_cover` (a second layer that pays when the whole mela's sales crash even if the
   rain gauge misses) is on only for the `pilot-mela` segment (trait `mela = commercial-street`). Randomisation is
   per identity, so it is balanced across arms.
4. **Live pricing config:** `rain_threshold_mm` (mela trigger) and `market_loading` are remote-config values read at
   quote time.
5. **Kill switches:** `voice_intake` and `voice_reply` control Sarvam speech-to-text and text-to-speech;
   `prediction_market` turns the rain markets on or off.

Code: [app/flags.py](app/flags.py) (evaluate once, `expose()` at display, `track()` for conversions) and
[app/main.py](app/main.py) (where each event fires).

## Rain markets (play money, Base Sepolia testnet)

[`/markets`](https://sloththin2.tail787363.ts.net/markets) is a Kalshi/Polymarket-style page for questions like
*"Will 15 mm or more of rain fall at Commercial Street between 4 and 10 PM on Saturday?"*

- **Contract:** [contracts/MausamMarket.sol](contracts/MausamMarket.sol), a binary constant-product market maker
  (the Gnosis/Omen fixed-product design): YES + NO prices sum to 1, buying YES pushes its price up, and a winning
  share pays 1 credit. Tests: [tests/test_market_contract.py](tests/test_market_contract.py) and
  [tests/test_market_flow.py](tests/test_market_flow.py).
- **Play money:** everyone gets 1,000 free credits with no value. Nothing can be bought or withdrawn; it's not
  betting or investing.
- **No wallet needed:** the server signs each trade with one operator key and pays the testnet gas, so it is
  custodial. The contract still enforces every balance, price and payout, and each trade links to Basescan.
- **Resolution:** from Open-Meteo hourly rainfall. Each market's rule (coordinates, time windows, threshold) is in
  [contracts/deployments.json](contracts/deployments.json), so anyone can recompute it
  (`scripts/markets.py resolve --dry-run`).
- **Why it's here:** each market starts at the rain odds MausamCover's pricing assumes, so trading puts a public
  price on the insurer's assumption.
- **Flagsmith:** `prediction_market` is an environment-level kill switch for the whole section.

### How the insurance and the markets fit together (design; not wired up yet)

The vendor only ever sees insurance: a quote, **Cover me**, a small UPI/card payment, and an automatic payout if
it rains. The market sits behind the insurer:

1. **Premiums go to the insurer** and back the cover it sold. Claims are paid from its reserves.
2. **The insurer hedges with its own money:** having sold, say, ₹5 lakh of cover for one Saturday evening at one
   mela, it buys YES on that evening's contract. If it rains, the market payout refills the reserves that paid
   the claims. Weather traders take the other side and provide liquidity.
3. **Payouts don't depend on a liquidity provider:** every YES/NO pair is backed by credits locked when it is
   traded, so winning shares are always covered.

**Standard contracts** connect the two. Each contract is one standard unit, so many policies share it:

| Part | Standard |
|---|---|
| Place | a ~10 km grid cell (0.1° latitude/longitude) around the policy's coordinates |
| Time | one covered day/evening, with the business type's fixed window (evening 4–10 PM, night 5–11 PM, day 6 AM–6 PM) |
| Threshold | the policy's trigger level (10 / 15 / 25 mm) |

Contract key = `cell + date + window + threshold`. A 7-evening mela policy maps to 7 daily contracts; a farmer's
14 harvest days map to 14. When a policy is **paid**, it attaches to each matching contract (creating it, at the
insurer's odds, once paid exposure passes a minimum), and its payout adds to that contract's **insured exposure**,
which sizes the insurer's hedge. The same key maps to the closest listed market on a venue like Kalshi, with the
leftover basis risk shown openly. Today the quotes and the markets are separate: markets are opened from a fixed
list and start at the quote engine's rain odds.

```sh
uv run python scripts/markets.py balance   # operator wallet (fund it from a Base Sepolia faucet)
uv run python scripts/markets.py deploy    # deploy, writes contracts/deployments.json
uv run python scripts/markets.py create    # open the default markets
uv run python scripts/markets.py resolve   # resolve finished markets from Open-Meteo
uv run --group chain-dev python tests/test_market_flow.py
```

## Traffic

- **Real:** the public quote page (`/`, three taps: what you do, where, how much) and
  [@mausamcover_bot](https://t.me/mausamcover_bot) (the same three questions as buttons, or one voice note in
  Kannada, Hindi or English that Sarvam turns into the answers). On `/ops`, real traffic is shown separately from
  simulated traffic, overall and per business type.
- **Simulated panel:** [scripts/simulate_traffic.py](scripts/simulate_traffic.py). Each synthetic visitor is a new
  Flagsmith identity, so **Flagsmith picks the arm**. The visitor gets a business type and a persona (what they sell or
  grow, schooling, reading language, past insurance experience, cash cushion or loans, rain memories), and Sarvam's chat model, playing that persona,
  **reads the exact quote text that arm renders** (minus the "hackathon demo" footer, which both arms carry) and
  decides ACCEPT / ASK / IGNORE, then PAY / LEAVE. Nothing in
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
app/main.py       web quote page, guided Telegram bot, test payments, /ops console (password)
app/guard.py      rate limits, /ops password, webhook signatures, Sarvam daily budget
app/market.py     play-money rain markets: reads and relays trades to contracts/MausamMarket.sol (Base Sepolia)
contracts/        MausamMarket.sol, compiled ABI/bytecode, deployments.json (address + market rules)
app/engine.py     business types, pricing (rain cover + basis-gap cover priced by a simulated LMSR market), settlement
app/sarvam.py     speech-to-text, field extraction, faithful translation, text-to-speech
scripts/          Flagsmith setup (CLI), traffic simulator, integration check, market deploy/create/resolve
deploy/           systemd user service + Tailscale Funnel setup for a small Linux box
```

## Self-hosting Flagsmith

The demo uses Flagsmith Cloud with its managed data warehouse. The app also works with
[self-hosted Flagsmith](https://docs.flagsmith.com/deployment) (open source, Docker): set `FLAGSMITH_API_URL` in
`.env` to your instance's API (e.g. `http://minipc:8000/api/v1/`) and use that instance's server-side environment
key. Flags, segments, remote config and kill switches work as they are. Experimentation on a self-hosted instance
needs your own warehouse (ClickHouse or Databricks) connected to the environment, and `setup_flagsmith.sh` works
against it once the CLI points at that instance.

Sizing: Flagsmith + Postgres + ClickHouse wants a few GB of disk and RAM, so it suits a small server (e.g. an i5 mini
PC with 16 GB), not the 2 GB / 8 GB thin client that runs the app. Over Tailscale, the instance can stay private:
only the app talks to it.

## Abuse protection

The demo is public, so nobody should be able to burn API credits or put fake events into the experiment
([app/guard.py](app/guard.py)):
- `/ops` is behind a password, and only the browser or chat that received a quote can accept it or ask about it.
- Payments count only through a signed Razorpay (test) callback or webhook. WhatsApp webhooks need a valid Twilio signature.
- Rate limits per IP (quotes, actions) and per Telegram chat (messages, voice notes up to 60 s), plus a daily cap on Sarvam calls.
- A repeated "What does this mean?" on the same quote counts once.

## Limits (honest)

- The prices, trigger frequencies and the sales index are synthetic. A real product needs a licensed insurer and
  IRDAI review; for farmers it would sit alongside the government crop scheme (PMFBY), not replace it.
- A simulated panel is not a market. It shows how copy *reads* to varied personas, and the real-traffic numbers are
  reported separately for that reason.
