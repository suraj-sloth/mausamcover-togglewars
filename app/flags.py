"""Flagsmith: the A/B experiment (`quote_style`), segment rollout, live config, events.

Flags in the Flagsmith environment (created by scripts/setup_flagsmith.sh):
  quote_style        multivariate, the EXPERIMENT flag. control = "terms" (policy terms),
                     variant key "story" = the same offer told as a bad-evening story.
  basis_gap_cover    boolean, segment-targeted: on for segment "pilot-mela" (trait mela == commercial-street)
  voice_intake       boolean kill switch for Sarvam speech-to-text
  voice_reply        boolean, Sarvam text-to-speech reply
  rain_threshold_mm  remote config (e.g. 15)
  market_loading     remote config (e.g. 1.25)

Events (Flagsmith Experimentation metrics):
  $flag_exposure       sent by the SDK when a quote is actually shown (expose())
  quote_accepted       primary metric: owner tapped "Cover me"
  premium_paid         secondary metric: test UPI payment completed (value = premium in INR)
  asked_clarification  guardrail: owner asked "what does this mean?"  (want: down)

One identity per person, the same for flags, exposures and conversions:
  web-<cookie uuid> on the web page, tg-<chat id> on Telegram.
"""

from __future__ import annotations

import atexit
import logging
from dataclasses import dataclass, field

from . import config

log = logging.getLogger("flags")
EXPERIMENT_FLAG = "quote_style"
STYLES = ("control", "story")

_client = None
FALLBACK = {"basis_gap_cover": True, "voice_intake": True, "voice_reply": False}


def _get():
    global _client
    if _client is None and config.FLAGSMITH_ENV_KEY:
        from flagsmith import Flagsmith

        kw = {"api_url": config.FLAGSMITH_API_URL} if config.FLAGSMITH_API_URL else {}  # self-hosted Flagsmith
        _client = Flagsmith(environment_key=config.FLAGSMITH_ENV_KEY, request_timeout_seconds=5,
                            enable_events=True, **kw)
        atexit.register(_client.close)  # send buffered events on shutdown
    return _client


@dataclass
class Evaluation:
    identity: str
    enabled: dict
    cfg: dict
    style: str = "control"          # which quote copy to render
    in_experiment: bool = False     # enrolled in the running experiment?
    variant: str | None = None      # variant key Flagsmith assigned (for the exposure event)
    experiment_id: int | None = None
    source: str = "flagsmith"
    traits: dict = field(default_factory=dict)

    def summary(self) -> dict:
        return {"style": self.style, "in_experiment": self.in_experiment, "variant": self.variant,
                "experiment_id": self.experiment_id, "enabled": self.enabled, "cfg": self.cfg,
                "source": self.source}


def evaluate(identity: str, place: str, business: str = "mela") -> Evaluation:
    """One Flagsmith call per request. Does NOT record an exposure (see expose()).
    Traits: business (mela / street / farm) and place; melas also send `mela`, which the pilot-mela segment uses."""
    traits = {"business": business, "place": place, **({"mela": place} if business == "mela" else {})}
    fs = _get()
    if fs is None:
        return Evaluation(identity, dict(FALLBACK), {}, source="fallback (no FLAGSMITH_ENV_KEY)", traits=traits)
    try:
        f = fs.get_identity_flags(identifier=identity, traits=traits)
        enabled = {}
        for k, default in FALLBACK.items():
            try:
                enabled[k] = f.is_feature_enabled(k)
            except Exception:  # flag not created yet
                enabled[k] = default
        cfg = {}
        for k in ("rain_threshold_mm", "market_loading"):
            try:
                v = f.get_feature_value(k)
                if v not in (None, ""):
                    cfg[k] = float(v)
            except Exception:
                pass
        ev = Evaluation(identity, enabled, cfg, traits=traits)
        try:
            flag = f.get_flag(EXPERIMENT_FLAG)
            value = str(flag.value or "control")
            ev.style = value if value in STYLES else "control"
            exp = getattr(flag, "experiment", None)
            ev.in_experiment = bool(flag.enabled and exp and exp.in_experiment and flag.variant)
            ev.variant = getattr(flag, "variant", None)
            ev.experiment_id = getattr(exp, "id", None) if exp else None
        except Exception as e:
            log.warning("experiment flag missing: %s", e)
        return ev
    except Exception as e:
        log.warning("flagsmith failed: %s", e)
        return Evaluation(identity, dict(FALLBACK), {}, source=f"fallback ({e.__class__.__name__})", traits=traits)


def expose(ev: Evaluation):
    """Call at the moment the quote is actually shown to the person."""
    fs = _get()
    if fs is None or not ev.in_experiment:
        return
    fs.track_exposure_event(EXPERIMENT_FLAG, identifier=ev.identity, value=ev.variant, traits=ev.traits,
                            metadata={"experiment_id": ev.experiment_id})


def track(event: str, identity: str, value: float | None = None):
    fs = _get()
    if fs is None:
        return
    try:
        fs.track_event(event, identifier=identity, value=value)
    except Exception as e:
        log.warning("track %s failed: %s", event, e)


_env_cache: dict[str, tuple[float, bool]] = {}


def env_enabled(feature: str, default: bool = False, ttl: float = 20.0) -> bool:
    """Environment-level on/off (no identity, so no traits are written). Used for kill switches like
    prediction_market. Cached for `ttl` seconds."""
    import time
    hit = _env_cache.get(feature)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    fs = _get()
    val = default
    if fs is not None:
        try:
            val = fs.get_environment_flags().is_feature_enabled(feature)
        except Exception as e:
            log.warning("env flag %s: %s", feature, e)
    _env_cache[feature] = (time.time(), val)
    return val
