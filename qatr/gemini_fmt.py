"""Format a finished transcript with Gemini: title, headings and the text.

One job, one rule: the words of the lecture are never rewritten. The model gets
the transcript with its [mm:ss] marks and returns the same text split under
Arabic headings, with only one change allowed - an English word the recognizer
wrote in Arabic letters comes back in Latin letters.

The answer is checked before it is used: if the Arabic letters of a chunk come
back shorter than they went in, the model changed the lecture, and that chunk
keeps its original text and only its headings are taken.
"""
from __future__ import annotations

import json
import logging
import re
import time

log = logging.getLogger("qatr.gemini_fmt")

CHUNK = 9000                  # characters per call: keeps the answer well inside the output limit
RETRIES = 3

PROMPT = """You format the transcript of an Egyptian medical lecture for a study document.

You get the transcript in parts, every paragraph starting with its time [mm:ss].
Return JSON only, no prose:

{"title": "<a short specific ARABIC title for the whole lecture>",
 "blocks": [{"type": "h1", "text": "<ARABIC section heading>", "start": "mm:ss"},
            {"type": "h2", "text": "<ARABIC subheading>", "start": "mm:ss"},
            {"type": "p",  "text": "<the transcript text of this part>", "start": "mm:ss"}]}

Rules, in order of importance:
1. NEVER change, drop, reorder or add an Arabic word. The p blocks together must carry the lecture
   word for word. The only change you may make is turning an English word that was written in Arabic
   letters into Latin letters (ديزيز -> disease, روتاتور كاف -> rotator cuff, امبينجمينت -> impingement).
2. Every h1 starts a section, every h2 a subsection inside it. Headings are Arabic, specific and
   medical ("تصنيف الكسور", "اختبارات وظائف الكبد"), never generic ("افتتاح المحاضرة", "المواد الدراسية").
3. Give each heading the start time of the part where it really begins, copied from the text.
4. 3 to 12 h1 sections over the whole lecture. Never a heading with no text under it.

TEXT:
"""


def _arabic_letters(text: str) -> int:
    return len(re.findall(r"[\u0621-\u064a]", text))


def _parse(raw: str) -> dict | None:
    text = re.sub(r"^```(?:json)?|```$", "", (raw or "").strip(), flags=re.M).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except Exception:                    # noqa: BLE001 - a truncated answer is retried
        return None


def _stamp(value) -> float | None:
    match = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", str(value or "").strip())
    if not match:
        return None
    first, second, third = match.groups()
    return float(int(first) * 60 + int(second)) if third is None else float(
        int(first) * 3600 + int(second) * 60 + int(third))


def _chunks(text: str) -> list[str]:
    pieces = re.split(r"(?=\[\d{1,2}:\d{2}\])", text)
    out, current = [], ""
    for piece in pieces:
        if not piece.strip():
            continue
        if len(current) + len(piece) > CHUNK and current:
            out.append(current)
            current = ""
        current += piece
    if current.strip():
        out.append(current)
    return out or [text]


def _client(cfg):
    from google import genai

    return genai.Client(api_key=getattr(cfg, "gemini_api_key", "") or "",
                        http_options={"api_version": "v1beta"})


def _ask(client, model: str, prompt: str) -> str:
    response = client.models.generate_content(model=model, contents=[prompt])
    return getattr(response, "text", "") or ""


def format_transcript(text: str, cfg) -> dict:
    """-> {"title": str|None, "blocks": [...], "status": "ok"|"no-key"|"failed"}"""
    if not (getattr(cfg, "gemini_api_key", "") or ""):
        return {"title": None, "blocks": [], "status": "no-key"}
    try:
        client = _client(cfg)
    except Exception:                    # noqa: BLE001 - no client, no formatting
        log.exception("no Gemini client")
        return {"title": None, "blocks": [], "status": "failed"}

    models: list[str] = []
    for name in (getattr(cfg, "repair_model", ""), "gemini-3.5-flash", "gemini-3.5-flash-lite"):
        if name and name not in models:
            models.append(name)
    title: str | None = None
    blocks: list[dict] = []
    model_at = 0                 # a model that answers is kept for the rest of the lecture
    last_was_quota = False
    for chunk in _chunks(text):
        data = None
        attempt = 0
        while attempt < RETRIES:
            try:
                raw = _ask(client, models[model_at], PROMPT + chunk)
                data = _parse(raw)
                if data:
                    break
            except Exception as exc:     # noqa: BLE001 - a busy or missing model is not a lost lecture
                message = str(exc)
                log.warning("gemini failed on a chunk with %s (%s)", models[model_at], message[:160])
                last_was_quota = "429" in message or "RESOURCE_EXHAUSTED" in message
                missing = ("404" in message or "NOT_FOUND" in message or last_was_quota)
                if missing and model_at + 1 < len(models):
                    model_at += 1
                    log.warning("gemini: %s refused, moving to %s", models[model_at - 1], models[model_at])
                    continue
                time.sleep(3 * (attempt + 1))
            attempt += 1
        if not data:
            return {"title": title, "blocks": blocks,
                    "status": "quota" if last_was_quota else "failed"}
        if not title and isinstance(data.get("title"), str):
            title = data["title"].strip()
        kept = [b for b in (data.get("blocks") or []) if isinstance(b, dict) and b.get("text")]
        text_in = "".join(str(b.get("text", "")) for b in kept if b.get("type") == "p")
        # the guard: the Arabic of the answer has to be the Arabic of the input
        if kept and _arabic_letters(text_in) < 0.97 * _arabic_letters(chunk):
            log.warning("gemini changed the lecture in a chunk (%d vs %d Arabic letters) - "
                        "keeping the original text and only the headings",
                        _arabic_letters(text_in), _arabic_letters(chunk))
            stamp = re.search(r"\[(\d{1,2}:\d{2})\]", chunk)
            kept = [b for b in kept if b.get("type") in ("h1", "h2")]
            kept.append({"type": "p", "text": chunk.strip(),
                         "start": stamp.group(1) if stamp else None})
        for block in kept:
            kind = str(block.get("type") or "p").lower()
            blocks.append({"type": kind if kind in ("h1", "h2", "p") else "p",
                           "text": str(block.get("text")).strip(),
                           "start": _stamp(block.get("start"))})
    if not blocks:
        return {"title": title, "blocks": [], "status": "failed"}
    return {"title": title, "blocks": blocks, "status": "ok"}
