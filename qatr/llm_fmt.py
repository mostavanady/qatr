"""One keyless model pass over a finished transcript: title, outline, term map.

The lecture is handled in two small steps, because a single big answer gets
truncated:

1. **per part** - every chunk of the transcript goes in with its [mm:ss] marks
   and comes back as one short Arabic sentence about what that part covers,
   plus the English words the recognizer wrote in Arabic letters. The answer is
   tiny, so it never runs out of tokens;
2. **once** - the parts come back as a list of {start, topic}, and a second call
   turns that list into the lecture title and the section/subsection outline,
   with the time each heading really starts at. The input is a few lines, so
   this answer is small too.

Order of service: the account's own Workers AI worker (`ROCKET_LLM_URL`, no key),
then the free public endpoint, then nothing - the caller keeps its local
outline and its lexicon and the document still ships.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request

log = logging.getLogger("qatr.llm_fmt")

ENDPOINT = "https://text.pollinations.ai/openai"
RATE_WAIT = 48
MAX_TRIES = 3
CHUNK = 6000          # the free public tier counts bytes, and Arabic is two per letter

WORKER_URL = os.environ.get("ROCKET_LLM_URL", "").strip()
WORKER_SECRET = os.environ.get("ROCKET_LLM_SECRET", "").strip()

SYS = "You reply only with JSON."

STAGE_ONE = (
    "The text is one part of an Arabic transcript of a medical lecture. Every paragraph starts "
    "with its time in the recording, written [mm:ss].\n"
    "Reply with JSON only: "
    '{"topic":"<one short Arabic sentence: what this part of the lecture is about>",'
    '"terms":[["<arabic as written>","<english latin>"]]}\n'
    "topic: Egyptian Arabic, concrete, no filler.\n"
    "terms: EVERY English word that the recognizer wrote in Arabic letters - even a short one, even "
    "one that repeats - e.g. "
    "روتاتور كاف -> rotator cuff ; امبينجمينت -> impingement ; سيندروم -> syndrome. "
    "The second element MUST be Latin letters. Skip ordinary Arabic words. If there are none, "
    'use "terms": [].\n\nTEXT:\n'
)

STAGE_TWO = (
    "You get the parts of one Arabic medical lecture, in order, as JSON lines "
    '{"start":"mm:ss","topic":"..."}.\n'
    "Reply with JSON only: "
    '{"title":"...","sections":[{"title":"...","start":"mm:ss","children":['
    '{"title":"...","start":"mm:ss"}]}]}\n'
    "title: a short, specific ARABIC title for the lecture.\n"
    "sections: 3 to 12 ARABIC headings in order. Every title must be specific and medical, like "
    "«تصنيف الكسور» or «اختبارات وظائف الكبد», and never generic: no «افتتاح المحاضرة», no "
    "«المواد الدراسية», no bare «مقدمة». \"start\" is the start of the part where that section "
    "begins, copied from the input.\n"
    "children: 0 to 3 ARABIC subheadings inside a section, same rules, each with its own start.\n"
    "Never return a heading with no content under it.\n\nPARTS:\n"
)


def _parse(raw):
    """The JSON object inside a model answer, or None."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    text = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j <= i:
        log.warning("model answer had no JSON: %r", raw[:200])
        return None
    try:
        return json.loads(text[i:j + 1])
    except Exception as exc:             # noqa: BLE001 - a truncated answer is dropped
        log.warning("model answer did not parse (%s): %r", exc, raw[:200])
        return None


def _worker_call(prompt, text, max_tokens):
    """The account's own Workers AI endpoint: no key, no outside service."""
    if not WORKER_URL:
        return None
    body = json.dumps({"prompt": prompt, "text": text[:14000],
                       "max_tokens": max_tokens}).encode()
    request = urllib.request.Request(
        WORKER_URL, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 # Cloudflare refuses the bare urllib agent (error 1010)
                 "User-Agent": "RocketBot/1.0",
                 "x-llm-secret": WORKER_SECRET})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
    except Exception as exc:             # noqa: BLE001 - the public endpoint is next
        log.warning("workers-ai call failed: %s: %s", type(exc).__name__, str(exc)[:160])
        return None
    answer = data.get("answer")
    if isinstance(answer, dict):
        return answer
    if not isinstance(answer, str) or not answer.strip():
        log.warning("workers-ai answered nothing usable: %r", str(data)[:200])
        return None
    return _parse(answer)


def _public_call(prompt, text, max_tokens):
    """The free public endpoint, for when the account's worker is unavailable."""
    body = json.dumps({"model": "openai", "max_tokens": max_tokens,
                       "messages": [{"role": "system", "content": SYS},
                                    {"role": "user", "content": prompt + text[:4000]}]}).encode()
    for _ in range(MAX_TRIES):
        request = urllib.request.Request(ENDPOINT, data=body,
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                data = json.loads(response.read().decode("utf-8", "replace"))
            return _parse(data["choices"][0]["message"]["content"])
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:200]
            except Exception:            # noqa: BLE001 - the code is the useful part
                pass
            log.warning("model HTTP %s: %s", exc.code, detail)
            if exc.code in (402, 429):
                time.sleep(RATE_WAIT)
                continue
            time.sleep(4)
        except Exception as exc:         # noqa: BLE001 - a bad answer is not fatal
            log.warning("model call failed: %s: %s", type(exc).__name__, str(exc)[:160])
            time.sleep(4)
    return None


def _call(prompt, text, max_tokens):
    answer = _worker_call(prompt, text, max_tokens)
    if answer is not None:
        return answer
    return _public_call(prompt, text, max_tokens)


def _chunks(text):
    """Cut at the [mm:ss] marks, so every chunk starts with its own time."""
    pieces = re.split(r"(?=\[\d{1,2}:\d{2}\])", text)
    out: list[str] = []
    current = ""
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


def _terms_from(pairs, terms):
    for pair in pairs or []:
        try:
            arabic, english = str(pair[0]).strip(), str(pair[1]).strip()
        except Exception:                # noqa: BLE001 - a malformed pair is skipped
            continue
        if (arabic and english and arabic != english
                and re.search(r"[\u0600-\u06FF]", arabic)
                and not re.search(r"[\u0600-\u06FF]", english)):
            terms.setdefault(arabic, english)


def format_transcript(text):
    """-> {"title": str|None, "sections": [...], "terms": {arabic: english}}"""
    chunks = [c for c in _chunks(text) if len(c.strip()) >= 400] or _chunks(text)
    terms: dict[str, str] = {}
    parts: list[dict] = []
    for number, chunk in enumerate(chunks):
        if number:
            time.sleep(1)
        stamp = re.search(r"\[(\d{1,2}:\d{2})\]", chunk)
        answer = _call(STAGE_ONE, chunk, 1500)
        if not answer:
            continue
        topic = str(answer.get("topic") or "").strip()
        found = answer.get("terms") or []
        _terms_from(found, terms)
        # a thin answer means the part was too long to enumerate: ask again in
        # two halves, one extra call each, and only when it looks thin
        if len(found) < 20 and len(chunk) > 1200:
            half = len(chunk) // 2
            cut = chunk.rfind(" [", 0, half) or half
            for piece in (chunk[:cut], chunk[cut:]):
                if len(piece.strip()) < 400:
                    continue
                more = _call(STAGE_ONE, piece, 1500)
                if more:
                    _terms_from(more.get("terms"), terms)
        if topic:
            parts.append({"start": stamp.group(1) if stamp else None, "topic": topic})
    if not parts:
        log.warning("model: no topics, the local outline stands")
        return {"title": None, "sections": [], "terms": terms}

    outline = _call(STAGE_TWO, json.dumps(parts, ensure_ascii=False), 1600) or {}
    sections = []
    for item in outline.get("sections") or []:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        children = []
        for child in (item.get("children") or [])[:3]:
            if isinstance(child, dict) and child.get("title"):
                children.append({"title": str(child["title"]).strip(),
                                 "start": _stamp(child.get("start"))})
            elif isinstance(child, str) and child.strip():
                children.append({"title": child.strip(), "start": None})
        sections.append({"title": str(item["title"]).strip(),
                         "start": _stamp(item.get("start")),
                         "children": children})
    sections.sort(key=lambda entry: entry.get("start") or 0.0)
    title = outline.get("title")
    return {"title": str(title).strip() if isinstance(title, str) and title.strip() else None,
            "sections": sections[:14], "terms": terms}


def _stamp(value):
    """The model's "mm:ss" (or "h:mm:ss", or a number) as seconds, or None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", str(value).strip())
    if not match:
        return None
    first, second, third = match.groups()
    if third is None:
        return float(int(first) * 60 + int(second))
    return float(int(first) * 3600 + int(second) * 60 + int(third))


if __name__ == "__main__":               # pragma: no cover - a manual check
    import sys

    print(json.dumps(format_transcript(sys.stdin.read()), ensure_ascii=False, indent=1))
