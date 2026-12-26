"""Transcription engines.

Gemini Transcribe 1 is the default: free tier, up to 8 hours of audio per
request, word-level accuracy, and a 1,000-term custom vocabulary, which is what
keeps English medical terms spelled correctly inside Egyptian Arabic speech.

Groq (whisper-large-v3) is the fallback: much smaller free daily allowance, so
it is only used when explicitly selected or when no Gemini key is set.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from .config import Config

log = logging.getLogger(__name__)


class TranscribeError(RuntimeError):
    pass


class QuotaError(TranscribeError):
    """The free daily allowance is used up; retrying now will not help."""


class InvalidKeyError(TranscribeError):
    """The provider rejected this user's key, so it should be replaced."""


def next_reset_local() -> str:
    """Gemini's daily quota resets at midnight Pacific; say it in the user's time."""
    pacific = ZoneInfo("America/Los_Angeles")
    cairo = ZoneInfo("Africa/Cairo")
    now = datetime.now(pacific)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(cairo).strftime("%H:%M")


def quota_message() -> str:
    # Same words whether the free tier ran out or the bot is simply busy: the
    # user never hears about quotas or daily limits.
    return BUSY_MESSAGE


BUSY_MESSAGE = "في ضغط على البوت دلوقتي 🙏 استنى شوية وجرّب تاني"


def _status(exc: Exception) -> int | None:
    for attr in ("code", "status_code", "http_status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    return None


def _looks_like_quota(message: str) -> bool:
    low = message.lower()
    return any(word in low for word in ("429", "resource_exhausted", "quota", "rate limit", "too many requests"))


class RateLimiter:
    """Hold estimated audio-token use under the free tier's tokens-per-minute cap.

    Gemini bills audio at 25 tokens per second, so a 40-minute chunk is about
    60,000 tokens. Two of those inside one minute would break the 100,000 TPM
    free ceiling, which returns 429. This spaces them out instead.
    """

    def __init__(self, tokens_per_minute: int):
        self.tokens_per_minute = tokens_per_minute
        self.window: deque[tuple[float, int]] = deque()
        self._lock = threading.Lock()

    def _trim(self, now: float) -> None:
        while self.window and now - self.window[0][0] > 60:
            self.window.popleft()

    def reserve(self, tokens: int) -> float:
        with self._lock:
            return self._reserve(tokens)

    def _reserve(self, tokens: int) -> float:
        waited = 0.0
        while True:
            now = time.monotonic()
            self._trim(now)
            used = sum(count for _, count in self.window)
            if not self.window or used + tokens <= self.tokens_per_minute:
                self.window.append((now, tokens))
                return waited
            sleep_for = 60 - (now - self.window[0][0]) + 1
            sleep_for = max(1.0, min(sleep_for, 61.0))
            time.sleep(sleep_for)
            waited += sleep_for

    def note_actual(self, tokens: int) -> None:
        with self._lock:
            self._note_actual(tokens)

    def _note_actual(self, tokens: int) -> None:
        if self.window:
            ts, _ = self.window[-1]
            self.window[-1] = (ts, tokens)


def _gemini_text(response) -> str:
    pieces: list[str] = []
    for part in getattr(response, "parts", None) or []:
        block = getattr(part, "audio_transcription", None)
        text = getattr(block, "text", None) if block is not None else None
        if text:
            pieces.append(text)
    if pieces:
        return "".join(pieces).strip()
    return (getattr(response, "text", None) or "").strip()


# gemini-transcribe-1 rejects developer instructions ("Developer instruction is
# not enabled for this model"), so the Latin-script rule cannot travel with the
# audio. The transcript is repaired afterwards in qatr/latinize.py instead.


TRANSCRIBE_HINT = (
    "Write this Egyptian-Arabic lecture down in full, from the first word to the last. "
    "Everything that was said has to be there: never summarise, never shorten, never drop an "
    "idea, an example or a number.\n"
    "Write it as readable study text, not as a literal transcript: connected sentences, correct "
    "spelling, no spoken filler (\"يعني\" / \"آه\" / \"طيب\" / \"خلاص\"), no repeated words, no "
    "broken sentences. Keep the lecturer's order and his meaning exactly.\n"
    "Keep the Arabic Egyptian exactly as he said it - never turn it into formal Arabic and never "
    "change his wording; the only work on the Arabic is dropping filler, fixing spelling and "
    "joining broken sentences.\n"
    "Every English word - a term, a test, a drug, a device, a score - must be written in LATIN "
    "letters, spelled correctly: \"measure\", not \"ميجر\"; \"peripheral arterial disease\", not "
    "\"البريفيريال ارتريال ديزيز\". A Latin term (a muscle, a bone, a nerve) stays Latin as it is. "
    "Writing an English word in Arabic letters is an error.\n"
    "Return the text only."
)


def _transcription_config(types, terms: list[str]):
    """Verbatim transcription settings, degrading quietly on older SDKs.

    The Google SDK has moved these fields around between releases; a shape the
    installed version rejects must not cost the whole lecture.
    """
    # A long piece of Arabic runs past a default output cap and the tail of the
    # part is silently dropped, so ask for the largest output the model allows
    # and step down if this SDK or model refuses the number.
    caps = [65536, 32768, 16384, None]
    attempts = [
        {"custom_vocabulary": terms or None, "language_codes": []},
        {"custom_vocabulary": terms or None},
        {},
    ]
    for cap in caps:
        for kwargs in attempts:
            try:
                config = types.GenerateContentConfig(
                    audio_transcription_config=types.AudioTranscriptionConfig(**kwargs)
                )
                if cap:
                    config.max_output_tokens = cap
                return config
            except Exception:            # noqa: BLE001 - try the next shape
                continue
    return types.GenerateContentConfig()


class GeminiEngine:
    name = "gemini"

    def __init__(self, cfg: Config, api_key: str, limiter: RateLimiter | None = None):
        from google import genai  # imported here so Groq-only installs still boot

        if not api_key:
            raise InvalidKeyError("مفيش مفتاح")
        self.cfg = cfg
        self.client = genai.Client(
            api_key=api_key,
            http_options={"api_version": "v1beta"},
        )
        self.model = cfg.transcribe_model
        self.limiter = limiter or RateLimiter(100_000)

    def transcribe(self, path: Path, seconds: float, terms: list[str]) -> str:
        from google.genai import types

        estimate = int(seconds * 25)
        self.limiter.reserve(estimate)
        uploaded = self._upload(path)
        try:
            config = _transcription_config(types, terms)
            try:
                # an instruction alongside the audio: English words come out in
                # Latin letters from the start, so stage two has less to fix
                response = self._generate([uploaded, types.Part(text=TRANSCRIBE_HINT)], config)
            except Exception:            # noqa: BLE001 - this model may refuse it
                response = self._generate(uploaded, config)
        finally:
            self._delete(uploaded)

        usage = getattr(response, "usage_metadata", None)
        actual = getattr(usage, "prompt_token_count", None) if usage else None
        if isinstance(actual, int) and actual > 0:
            self.limiter.note_actual(actual)

        text = _gemini_text(response)
        if not text:
            raise TranscribeError("الموديل رجّع تفريغ فاضي للجزء ده")
        return text

    def _upload(self, path: Path):
        last: Exception | None = None
        for attempt in range(3):
            try:
                return self.client.files.upload(
                    file=str(path), config={"mime_type": "audio/mp3"}
                )
            except Exception as exc:  # transient upload failures
                last = exc
                if _looks_like_quota(str(exc)):
                    raise QuotaError(str(exc)) from exc
                time.sleep(5 * (attempt + 1))
        raise TranscribeError(f"فشل رفع الصوت لـ Gemini: {last}")

    def _delete(self, uploaded) -> None:
        try:
            self.client.files.delete(name=uploaded.name)
        except Exception:
            pass  # they expire on their own after 48 hours

    def _generate(self, uploaded, config):
        last: Exception | None = None
        for attempt in range(5):
            try:
                return self.client.models.generate_content(
                    model=self.model, contents=[uploaded], config=config
                )
            except Exception as exc:
                last = exc
                status = _status(exc)
                message = str(exc)
                if status in (401, 403) or "api key" in message.lower() or "api_key" in message.lower():
                    raise InvalidKeyError(message) from exc
                if status in (400, 404):
                    raise TranscribeError(message) from exc
                if _looks_like_quota(message) or status == 429:
                    wait = 30 * (attempt + 1)
                    time.sleep(wait)
                    continue
                time.sleep(10 * (attempt + 1))
        if last is not None and _looks_like_quota(str(last)):
            raise QuotaError(quota_message()) from last
        raise TranscribeError(f"Gemini فشل: {last}")


class GroqEngine:
    name = "groq"
    endpoint = "https://api.groq.com/openai/v1/audio/transcriptions"

    def __init__(self, cfg: Config, api_key: str = ""):
        if not cfg.groq_api_key:
            raise TranscribeError("مفتاح Groq مش موجود")
        self.cfg = cfg
        self.model = "whisper-large-v3"
        self.limiter = RateLimiter(1_800)   # Groq free: 1,800 audio-seconds/hour

    def transcribe(self, path: Path, seconds: float, terms: list[str]) -> str:
        self.limiter.reserve(int(seconds))
        hint = " ".join(terms[:40])[:900]
        data = {
            "model": self.model,
            "language": "ar",
            "response_format": "json",
            "temperature": "0",
        }
        if hint:
            data["prompt"] = hint
        last: Exception | None = None
        for attempt in range(5):
            with path.open("rb") as handle:
                files = {"file": (path.name, handle, "audio/mpeg")}
                response = requests.post(
                    self.endpoint,
                    headers={"Authorization": f"Bearer {self.cfg.groq_api_key}"},
                    data=data,
                    files=files,
                    timeout=1800,
                )
            if response.status_code == 200:
                text = (response.json().get("text") or "").strip()
                if not text:
                    raise TranscribeError("Groq رجّع تفريغ فاضي للجزء ده")
                return text
            last = TranscribeError(f"Groq {response.status_code}: {response.text[:300]}")
            if response.status_code in (401, 403, 404):
                raise last
            if response.status_code == 429:
                retry_after = response.headers.get("retry-after")
                time.sleep(float(retry_after) if retry_after and retry_after.isdigit() else 60 * (attempt + 1))
                continue
            time.sleep(10 * (attempt + 1))
        if last is not None and "429" in str(last):
            raise QuotaError(
                "الحد المجاني اليومي بتاع Groq خلص (ساعتين صوت في اليوم). جرّب تاني بكرة."
            ) from last
        raise TranscribeError(str(last))




class CloudflareEngine:
    """Workers AI whisper-large-v3-turbo: the zero-data-retention option.

    Model page says "Zero data retention: Yes". Free allowance is 10,000
    Neurons/day, and the model costs $0.000513 per audio minute, so that is
    roughly 3.5 hours of audio a day. Needs a Cloudflare account id and an API
    token with Workers AI permission.
    """

    name = "cloudflare"

    def __init__(self, cfg: Config, api_key: str = ""):
        if not (cfg.cf_account_id and cfg.cf_api_token):
            raise TranscribeError("محتاج CF_ACCOUNT_ID و CF_API_TOKEN")
        self.cfg = cfg
        self.url = (
            "https://api.cloudflare.com/client/v4/accounts/"
            f"{cfg.cf_account_id}/ai/run/@cf/openai/whisper-large-v3-turbo"
        )
        self.limiter = RateLimiter(250)   # ~10k neurons/day spread over a day

    def transcribe(self, path: Path, seconds: float, terms: list[str]) -> str:
        self.limiter.reserve(int(seconds / 60 * 1) or 1)
        last: Exception | None = None
        for attempt in range(4):
            audio = path.read_bytes()
            response = requests.post(
                self.url,
                headers={
                    "Authorization": f"Bearer {self.cfg.cf_api_token}",
                    "Content-Type": "audio/mpeg",
                },
                data=audio,
                timeout=1800,
            )
            if response.status_code == 200:
                payload = response.json()
                text = ((payload.get("result") or {}).get("text") or "").strip()
                if not text:
                    raise TranscribeError("Cloudflare رجّع تفريغ فاضي للجزء ده")
                return text
            last = TranscribeError(f"Cloudflare {response.status_code}: {response.text[:300]}")
            if response.status_code in (401, 403, 404):
                raise last
            if response.status_code == 429:
                raise QuotaError(
                    "الحد المجاني اليومي بتاع Cloudflare خلص (١٠ آلاف نيورون ≈ ٣.٥ ساعة صوت). "
                    "بيرجع بكرة."
                ) from last
            time.sleep(10 * (attempt + 1))
        raise TranscribeError(str(last))


def validate_key(api_key: str) -> bool:
    """Cheap check that a pasted key works, without spending audio quota."""
    from google import genai

    try:
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        client.models.get(model="gemini-transcribe-1")
        return True
    except Exception as exc:
        status = _status(exc)
        if status == 429 or _looks_like_quota(str(exc)):
            return True          # valid key, just rate limited right now
        return False


def make_engine(cfg: Config, api_key: str = "", limiter: RateLimiter | None = None):
    if cfg.engine == "groq":
        return GroqEngine(cfg, api_key)
    if cfg.engine == "cloudflare":
        return CloudflareEngine(cfg, api_key)
    return GeminiEngine(cfg, api_key, limiter)


class MockEngine:
    """Offline engine used by selftest.py: proves the plumbing without a key."""

    name = "mock"

    def __init__(self, *_args, **_kwargs):
        pass

    def transcribe(self, path: Path, seconds: float, terms: list[str]) -> str:
        return (
            "النهاردة هنتكلم عن الـ rotator cuff والـ supraspinatus. "
            "الـ tendon بيمر تحت الـ acromion، وأي impingement بيأثر على الـ abduction. "
            "الاختبار الأول هو الـ painful arc بين 60 و120 درجة."
        )


def transcribe_with_cf(cfg, path, seconds: float) -> str:
    """A second engine for a slice the Gemini transcriber keeps returning empty."""
    token = getattr(cfg, "cf_api_token", "") or ""
    account = getattr(cfg, "cf_account_id", "") or ""
    if not token or not account:
        return ""
    try:
        import requests as _requests

        with open(path, "rb") as handle:
            response = _requests.post(
                f"https://api.cloudflare.com/client/v4/accounts/{account}"
                "/ai/run/@cf/openai/whisper-large-v3-turbo",
                headers={"Authorization": f"Bearer {token}"},
                files={"file": (path.name, handle, "audio/mpeg")},
                timeout=300,
            )
        if response.status_code != 200:
            log.info("cloudflare whisper: %s", response.status_code)
            return ""
        return ((response.json().get("result") or {}).get("text") or "").strip()
    except Exception:                     # noqa: BLE001 - a fallback must never fail a job
        log.exception("cloudflare whisper failed")
        return ""


def transcribe_with_model(cfg, path, seconds: float, model: str = "") -> str:
    """Read one slice with a different Gemini model, for when the main one returns nothing.

    Same key, same free tier, no new account: a lite model still hears audio, and
    a second opinion on a slice beats losing the minute altogether.
    """
    from google import genai
    from google.genai import types

    key = getattr(cfg, "gemini_api_key", "") or ""
    if not key:
        return ""
    name = model or getattr(cfg, "summary_model", "") or "gemini-3.5-flash-lite"
    try:
        client = genai.Client(api_key=key, http_options={"api_version": "v1beta"})
        uploaded = client.files.upload(file=str(path), config={"mime_type": "audio/mp3"})
        try:
            response = client.models.generate_content(
                model=name,
                contents=[uploaded, types.Part(text=TRANSCRIBE_HINT)],
                config=types.GenerateContentConfig(max_output_tokens=32768),
            )
        finally:
            try:
                client.files.delete(name=uploaded.name)
            except Exception:             # noqa: BLE001
                pass
        return (getattr(response, "text", "") or "").strip()
    except Exception:                     # noqa: BLE001 - a fallback must never fail a job
        log.exception("second-model transcription failed")
        return ""
