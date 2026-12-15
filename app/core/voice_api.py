"""Text-to-speech and speech-to-text through online services (optional).

Instead of the local engines (Supertonic / Qwen3-TTS to speak, Whisper to
listen), an assistant can speak with a voice from a service, and every
assistant can listen through one. Services are kept in
config/voice_apis.json; their keys in secrets_store ("voiceapi:<id>").

Kinds:
- "openai": OpenAI or any server with the same API (Groq, LocalAI,
  Speaches, Kokoro-FastAPI…): POST {url}/audio/speech and
  {url}/audio/transcriptions.
- "elevenlabs": POST {url}/v1/text-to-speech/{voice_id} (raw PCM, wrapped
  here in a WAV), GET {url}/v1/voices, POST {url}/v1/speech-to-text.

An assistant's voice is "api:<provider>:<voice>". When the service fails
the caller speaks with the local fallback voice (see chat_runtime.synthesize)
and listening falls back to Whisper.
"""
import io
import json
import os
import re
import threading
import wave

import requests

from app import paths
from app.core import secrets_store

VOICE_APIS_JSON = os.path.join(paths.CONFIG_DIR, "voice_apis.json")
KINDS = ("openai", "elevenlabs")
DEFAULT_URLS = {"openai": "https://api.openai.com/v1", "elevenlabs": "https://api.elevenlabs.io"}
# Model names are editable per service: these are only what a new one starts with.
DEFAULT_MODELS = {
    "openai": {"tts": "gpt-4o-mini-tts", "stt": "gpt-4o-transcribe"},
    "elevenlabs": {"tts": "eleven_flash_v2_5", "stt": "scribe_v2"},
}
OPENAI_VOICES = ["alloy", "ash", "ballad", "cedar", "coral", "echo", "fable", "marin", "nova", "onyx", "sage",
                 "shimmer", "verse"]
PREFIX = "api:"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
VOICE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
TIMEOUT = 60
PCM_RATE = 24000
# ElevenLabs answers with ISO 639-3 codes; AuraVox works with ISO 639-1.
_ISO3 = {"eng": "en", "spa": "es", "fra": "fr", "deu": "de", "ita": "it", "por": "pt", "jpn": "ja", "kor": "ko",
         "zho": "zh", "cmn": "zh", "rus": "ru", "nld": "nl", "pol": "pl", "tur": "tr", "ara": "ar", "hin": "hi",
         "swe": "sv", "dan": "da", "fin": "fi", "nor": "no", "ces": "cs", "ell": "el", "hun": "hu", "ron": "ro",
         "ukr": "uk", "vie": "vi", "ind": "id", "tha": "th", "heb": "he", "cat": "ca", "bul": "bg", "hrv": "hr",
         "slk": "sk"}

_lock = threading.Lock()


class VoiceApiError(Exception):
    pass


def _key_name(pid: str) -> str:
    return f"voiceapi:{pid}"


def _read() -> dict:
    try:
        with open(VOICE_APIS_JSON, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def load() -> list:
    out = []
    for p in _read().get("providers") or []:
        if isinstance(p, dict) and ID_RE.match(str(p.get("id") or "")) and p.get("kind") in KINDS:
            out.append(p)
    return out


def get_provider(pid: str):
    return next((p for p in load() if p["id"] == pid), None)


def stt_provider():
    """The service that listens for every assistant, or None (Whisper)."""
    pid = _read().get("stt") or ""
    p = get_provider(pid) if pid else None
    return p if p and p.get("stt_model") and secrets_store.has(_key_name(p["id"])) else None


def state() -> dict:
    """For the browser: never the keys, only whether there is one."""
    return {"providers": [{**p, "has_key": secrets_store.has(_key_name(p["id"]))} for p in load()],
            "stt": _read().get("stt") or "", "kinds": list(KINDS), "default_urls": DEFAULT_URLS,
            "default_models": DEFAULT_MODELS, "openai_voices": OPENAI_VOICES}


def save(providers: list, stt: str = "") -> dict:
    """Replaces the services. Each: id, name, kind, url, tts_model,
    stt_model, voices [{id, name}]; `api_key` only when it changes ("" =
    keep it, `clear_key` = remove it). `stt`: the id of the one that
    listens ("" = Whisper)."""
    if not isinstance(providers, list) or len(providers) > 10:
        raise ValueError("invalid providers")
    clean, seen = [], set()
    for p in providers:
        if not isinstance(p, dict):
            raise ValueError("invalid provider")
        pid = str(p.get("id") or "").strip().lower()
        kind = p.get("kind")
        if not ID_RE.match(pid) or pid in seen:
            raise ValueError(f"invalid service id: {pid!r}")
        if kind not in KINDS:
            raise ValueError(f"invalid service kind: {kind!r}")
        url = str(p.get("url") or DEFAULT_URLS[kind]).strip().rstrip("/")
        if not re.match(r"^https?://[^\s]+$", url) or len(url) > 300:
            raise ValueError(f"invalid URL: {url!r}")
        voices = []
        for v in (p.get("voices") or [])[:200]:
            vid = str((v or {}).get("id") or "").strip()
            if VOICE_RE.match(vid) and vid not in {x["id"] for x in voices}:
                voices.append({"id": vid, "name": str(v.get("name") or vid).strip()[:60] or vid})
        model = lambda key: re.sub(r"\s", "", str(p.get(key) or ""))[:100]  # noqa: E731
        seen.add(pid)
        clean.append({"id": pid, "name": str(p.get("name") or pid).strip()[:60] or pid, "kind": kind, "url": url,
                      "tts_model": model("tts_model"), "stt_model": model("stt_model"), "voices": voices})
        key = p.get("api_key")
        if p.get("clear_key"):
            secrets_store.set(_key_name(pid), "")
        elif isinstance(key, str) and key.strip():
            secrets_store.set(_key_name(pid), key.strip())
    stt = str(stt or "")
    if stt and stt not in seen:
        raise ValueError(f"unknown service: {stt!r}")
    with _lock:
        os.makedirs(os.path.dirname(VOICE_APIS_JSON), exist_ok=True)
        tmp = VOICE_APIS_JSON + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"providers": clean, "stt": stt}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, VOICE_APIS_JSON)
    secrets_store.delete_prefix("voiceapi:", keep={_key_name(p["id"]) for p in clean})
    return state()


# ── Voice codes ────────────────────────────────────────────────────────

def is_api(code) -> bool:
    return str(code or "").lower().startswith(PREFIX)


def split(code: str):
    """"api:<provider>:<voice>" → (provider id, voice id), or (None, None)."""
    parts = str(code or "").split(":", 2)
    if len(parts) != 3 or parts[0].lower() != "api":
        return None, None
    return parts[1].lower(), parts[2]


def normalize(code: str) -> str:
    pid, vid = split(code)
    return f"{PREFIX}{pid}:{vid}" if pid is not None else str(code or "")


def code_for(pid: str, vid: str) -> str:
    return f"{PREFIX}{pid}:{vid}"


def voice_codes() -> set:
    return {code_for(p["id"], v["id"]) for p in load() if p.get("tts_model") for v in p.get("voices") or []}


def voices() -> list:
    """Every service voice for the assistant editor."""
    return [{"code": code_for(p["id"], v["id"]), "name": v["name"], "provider": p["name"], "kind": p["kind"]}
            for p in load() if p.get("tts_model") for v in p.get("voices") or []]


def voice_label(code: str) -> str:
    pid, vid = split(code)
    p = get_provider(pid) if pid else None
    v = next((x for x in (p or {}).get("voices") or [] if x["id"] == vid), None)
    return f"{(v or {}).get('name') or vid} ({(p or {}).get('name') or pid})"


# ── Requests ───────────────────────────────────────────────────────────

def _key(p: dict) -> str:
    key = secrets_store.get(_key_name(p["id"]))
    if not key:
        raise VoiceApiError(f"{p['name']}: no API key")
    return key


def _headers(p: dict) -> dict:
    key = _key(p)
    return {"xi-api-key": key} if p["kind"] == "elevenlabs" else {"Authorization": f"Bearer {key}"}


def _check(r, p: dict) -> None:
    if r.status_code >= 400:
        try:
            detail = r.json()
            detail = detail.get("detail") or detail.get("error") or detail
            if isinstance(detail, dict):
                detail = detail.get("message") or json.dumps(detail)[:200]
        except ValueError:
            detail = r.text[:200]
        raise VoiceApiError(f"{p['name']}: HTTP {r.status_code} {detail}")


def _wav_from_pcm(pcm: bytes, rate: int = PCM_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def synthesize(code: str, text: str, speed: float = 1.0, lang: str = "") -> bytes:
    """WAV (bytes) of `text` said by the service voice `code`."""
    pid, vid = split(code)
    p = get_provider(pid) if pid else None
    if not p or not p.get("tts_model"):
        raise VoiceApiError(f"unknown voice service: {pid}")
    if p["kind"] == "elevenlabs":
        body = {"text": text, "model_id": p["tts_model"]}
        if speed and abs(float(speed) - 1.0) > 0.01:
            body["voice_settings"] = {"speed": max(0.7, min(1.2, float(speed)))}
        if lang and len(lang) == 2 and ("flash_v2_5" in p["tts_model"] or "turbo_v2_5" in p["tts_model"]):
            body["language_code"] = lang
        r = requests.post(f"{p['url']}/v1/text-to-speech/{vid}", params={"output_format": f"pcm_{PCM_RATE}"},
                          headers=_headers(p), json=body, timeout=TIMEOUT)
        _check(r, p)
        return _wav_from_pcm(r.content)
    body = {"model": p["tts_model"], "voice": vid, "input": text, "response_format": "wav",
            "speed": max(0.25, min(4.0, float(speed or 1.0)))}
    r = requests.post(f"{p['url']}/audio/speech", headers=_headers(p), json=body, timeout=TIMEOUT)
    _check(r, p)
    if r.content[:4] != b"RIFF":  # some compatible servers ignore response_format
        raise VoiceApiError(f"{p['name']}: the answer is not a WAV file")
    return r.content


def _language(raw, text: str, languages, hint):
    from app.core import text_language

    lang = str(raw or "").lower().strip()
    lang = _ISO3.get(lang, lang)
    if len(lang) != 2:
        names = {"english": "en", "spanish": "es", "french": "fr", "german": "de", "italian": "it",
                 "portuguese": "pt", "japanese": "ja", "korean": "ko", "chinese": "zh", "russian": "ru"}
        lang = names.get(lang, "")
    allowed = set(languages or [])
    if not lang or (allowed and lang not in allowed):
        guess = text_language.detect(text) if text else None
        lang = guess if guess and (not allowed or guess in allowed) else ""
    return lang or hint or (sorted(allowed)[0] if allowed else "en")


def transcribe(wav: bytes, languages=None, hint: str = None, p: dict = None) -> tuple:
    """WAV bytes → (text, language) with the service that listens (or `p`).
    Only one allowed language is forced; with several the service detects it."""
    p = p or stt_provider()
    if not p:
        raise VoiceApiError("no speech-to-text service")
    languages = sorted(set(languages or []))
    forced = languages[0] if len(languages) == 1 else None
    files = {"file": ("audio.wav", wav, "audio/wav")}
    if p["kind"] == "elevenlabs":
        data = {"model_id": p["stt_model"], "tag_audio_events": "false"}
        if forced:
            data["language_code"] = forced
        r = requests.post(f"{p['url']}/v1/speech-to-text", headers=_headers(p), data=data, files=files,
                          timeout=TIMEOUT)
        _check(r, p)
        out = r.json()
        text, raw = str(out.get("text") or ""), out.get("language_code")
    else:
        data = {"model": p["stt_model"], "response_format": "verbose_json" if p["stt_model"] == "whisper-1" else "json"}
        if forced:
            data["language"] = forced
        r = requests.post(f"{p['url']}/audio/transcriptions", headers=_headers(p), data=data, files=files,
                          timeout=TIMEOUT)
        _check(r, p)
        out = r.json()
        text, raw = str(out.get("text") or ""), out.get("language")
    text = text.strip()
    return text, (forced or _language(raw, text, languages, hint))


def fetch_voices(pid: str) -> list:
    """The voices a service offers: ElevenLabs lists the account's voices;
    for OpenAI, its built-in ones."""
    p = get_provider(pid)
    if not p:
        raise VoiceApiError(f"unknown voice service: {pid}")
    if p["kind"] != "elevenlabs":
        return [{"id": v, "name": v.capitalize()} for v in OPENAI_VOICES]
    r = requests.get(f"{p['url']}/v1/voices", headers=_headers(p), timeout=30)
    _check(r, p)
    out = []
    for v in r.json().get("voices") or []:
        vid = str(v.get("voice_id") or "")
        if VOICE_RE.match(vid):
            out.append({"id": vid, "name": str(v.get("name") or vid)[:60]})
    return out
