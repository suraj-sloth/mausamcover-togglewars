"""Sarvam AI: speech-to-text, chat (field extraction + explanation), text-to-speech.

Endpoint shapes follow Sarvam's REST API; VERIFY model names and response
fields against current docs during the de-risk slot (models are env-configurable).
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
import shutil
import subprocess
import tempfile

import httpx

from . import config, guard

log = logging.getLogger("sarvam")
BASE = "https://api.sarvam.ai"
LANG_NAMES = {"kn-IN": "Kannada", "hi-IN": "Hindi", "en-IN": "English", "ta-IN": "Tamil", "te-IN": "Telugu"}


def _headers():
    return {"api-subscription-key": config.SARVAM_API_KEY}


def _post(path: str, **kw) -> httpx.Response:
    """POST with one retry: the venue network resets connections now and then."""
    if not guard.sarvam_spend():
        raise RuntimeError("Sarvam daily budget reached (SARVAM_DAILY_CAP)")
    for attempt in range(6):
        try:
            r = httpx.post(f"{BASE}{path}", headers=_headers(), timeout=60, **kw)
            if r.status_code == 429 and attempt < 5:  # rate limited: back off (Retry-After if given)
                time.sleep(float(r.headers.get("Retry-After") or 0) or 2 ** (attempt + 1))
                continue
            if r.status_code >= 500 and attempt < 5:
                continue
            if r.status_code >= 400:
                log.warning("sarvam %s -> %s %s", path, r.status_code, r.text[:300])
            r.raise_for_status()
            return r
        except httpx.TransportError:
            if attempt == 5:
                raise
            log.warning("sarvam %s transport error, retrying", path)
    raise RuntimeError("unreachable")


def enabled() -> bool:
    return bool(config.SARVAM_API_KEY)


def _to_wav(data: bytes, content_type: str) -> tuple[bytes, str, str]:
    """WhatsApp voice notes are OGG/Opus. Convert to 16k WAV if ffmpeg exists."""
    if "wav" in content_type or not shutil.which("ffmpeg"):
        ext = "ogg" if "ogg" in content_type else "wav"
        return data, f"audio.{ext}", content_type or "audio/ogg"
    with tempfile.NamedTemporaryFile(suffix=".ogg") as src, tempfile.NamedTemporaryFile(suffix=".wav") as dst:
        src.write(data)
        src.flush()
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src.name, "-ar", "16000", "-ac", "1", dst.name],
                       check=True)
        return open(dst.name, "rb").read(), "audio.wav", "audio/wav"


def transcribe(audio: bytes, content_type: str) -> dict:
    """-> {'text': str, 'language': 'kn-IN' | ...}"""
    data, name, ctype = _to_wav(audio, content_type)
    r = _post("/speech-to-text", files={"file": (name, data, ctype)},
              data={"model": config.SARVAM_STT_MODEL, "language_code": "unknown"})
    j = r.json()
    return {"text": j.get("transcript", ""), "language": j.get("language_code") or "en-IN"}


def chat(system: str, user: str, max_tokens: int = 1500, temperature: float = 0.2) -> str:
    r = _post("/v1/chat/completions", json={
        "model": config.SARVAM_CHAT_MODEL,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": temperature, "max_tokens": max_tokens,
    })
    text = r.json()["choices"][0]["message"]["content"] or ""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()  # strip reasoning, if any


def _extract_sys() -> str:
    from . import engine
    opts = "; ".join(f'{k} = {b["label"]}, places: ' + ", ".join(f"{pk} ({pl['name']})" for pk, pl in b["places"].items())
                     for k, b in engine.BUSINESSES.items())
    return ("Extract fields from a message by a small business owner or farmer in India (any Indian language). "
            'Return ONLY JSON: {"business": key|null, "place": key|null, "amount_inr": int|null}. '
            f"Businesses and their place keys: {opts}. amount_inr is sales on a good day/evening, or for a farmer "
            'the harvest value, in rupees ("8 hazaar" = 8000, "2 lakh" = 200000). Use null for anything not said.')


def extract(text: str) -> dict:
    try:
        raw = chat(_extract_sys(), text)
        m = re.search(r"\{.*\}", raw, re.S)
        return json.loads(m.group(0)) if m else {}
    except Exception as e:
        log.warning("extract failed: %s", e)
        return {}


TRANSLATE_SYS = """Translate this message for a small business owner or farmer into {lang}. Translate faithfully:
keep the same sentences, order, tone and framing, and every number and rupee amount exactly as given.
Do not add, remove, summarise or explain anything. Plain text, no markdown. Output only the translation."""


def translate(text: str, language: str) -> str:
    """Faithful translation. It must not rewrite the copy, or the two experiment arms would blur."""
    return chat(TRANSLATE_SYS.format(lang=LANG_NAMES.get(language, "English")), text)


def tts(text: str, language: str) -> bytes:
    r = _post("/text-to-speech", json={
        "inputs": [text[:480]], "target_language_code": language if language in LANG_NAMES else "en-IN",
        "model": config.SARVAM_TTS_MODEL,
    })
    return base64.b64decode(r.json()["audios"][0])
