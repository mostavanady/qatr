"""Replace the English terms the transcriber wrote in Arabic letters.

One small model call returns a list of pairs only - {"ar": ..., "en": ...} - and
the code swaps a word only when that exact Arabic fragment is in the text. The
model never returns the lecture, so it cannot shorten it, reorder it or change a
sentence: the worst it can do is propose a pair the text does not contain.
"""
from __future__ import annotations

import json
import logging
import re
import time

log = logging.getLogger("qatr.termsfix")

PROMPT = """You get a transcript of an Egyptian medical lecture. Some English terms were written in
Arabic letters ("ديزيز" = disease, "كوزيس" = causes, "ميجر" = measure).

List every Arabic fragment that is really an English term, with the correct English spelling.
Answer with JSON only, no prose:
{"terms": [{"ar": "<the fragment exactly as it appears in the text>", "en": "<the english term>"}]}
Ordinary Arabic words must not appear in the list. If there is nothing to fix: {"terms": []}."""

SPELL_PROMPT = """You are correcting the spelling of Latin-script medical words in a transcript.
You get the list of Latin words that appear in it. Return the ones that are misspelled, with the
correct spelling. Only words written in Latin letters; never touch an Arabic word; never invent a
word that is not in the list.

Answer with JSON only:
{"fixes": [{"wrong": "<the word as written>", "right": "<the correct spelling>"}]}
If every word is correct: {"fixes": []}."""

LATIN = re.compile(r"[A-Za-z][A-Za-z'\-]+")
ARABIC_WORD = re.compile(r"^[\u0600-\u06ff][\u0600-\u06ff\s\-]*$")


def latin_share(text: str) -> float:
    """The share of the words that are written in Latin letters, as a percentage."""
    words = text.split()
    return 100 * len(LATIN.findall(text)) / max(len(words), 1)


def parse_pairs(raw: str) -> list[tuple[str, str]]:
    """The {ar, en} pairs out of the model's JSON, dropping anything that is not one."""
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(raw[start:end + 1])
    except Exception:                    # noqa: BLE001 - a malformed answer fixes nothing
        return []
    pairs: list[tuple[str, str]] = []
    for item in data.get("terms") or []:
        if not isinstance(item, dict):
            continue
        ar = str(item.get("ar") or "").strip()
        en = str(item.get("en") or "").strip()
        if len(ar) < 3 or not ARABIC_WORD.match(ar):
            continue
        if not en or not en.replace(" ", "").isascii():
            continue
        pairs.append((ar, en))
    return pairs


def apply(text: str, pairs: list[tuple[str, str]]) -> tuple[str, list[tuple[str, str]]]:
    """Swap each pair only where that exact fragment stands alone in the text."""
    applied: list[tuple[str, str]] = []
    for ar, en in sorted(pairs, key=lambda pair: len(pair[0]), reverse=True):
        pattern = r"(?<![\u0600-\u06ff])" + re.escape(ar) + r"(?![\u0600-\u06ff])"
        if re.search(pattern, text):
            text = re.sub(pattern, en, text)
            applied.append((ar, en))
    return text, applied


def latin_words(text: str, limit: int = 400) -> list[str]:
    """The distinct Latin words in the transcript, longest first."""
    words = {w.strip("،.,!?؟;:()") for w in LATIN.findall(text)}
    return sorted((w for w in words if len(w) > 3), key=len, reverse=True)[:limit]


def fix_spelling(text: str, cfg, client=None) -> tuple[str, list[tuple[str, str]]]:
    """One small call corrects the Latin words only; the code swaps them literally."""
    words = latin_words(text)
    if not words:
        return text, []
    if client is None:
        from google import genai

        client = genai.Client(api_key=cfg.gemini_api_key,
                              http_options={"api_version": "v1beta"})
    fixes: list[tuple[str, str]] = []
    for model in [m for m in (getattr(cfg, "repair_model", ""), getattr(cfg, "summary_model", "")) if m]:
        try:
            response = client.models.generate_content(
                model=model, contents=[SPELL_PROMPT, ", ".join(words)])
            raw = getattr(response, "text", "") or ""
            start, end = raw.find("{"), raw.rfind("}")
            if start < 0 or end <= start:
                continue
            data = json.loads(raw[start:end + 1])
            for item in data.get("fixes") or []:
                wrong = str(item.get("wrong") or "").strip()
                right = str(item.get("right") or "").strip()
                if wrong and right and wrong in words and right.isascii():
                    fixes.append((wrong, right))
            break
        except Exception as exc:         # noqa: BLE001 - a busy model leaves the text alone
            log.warning("spelling pass with %s failed: %s", model, str(exc)[:120])
    applied: list[tuple[str, str]] = []
    for wrong, right in fixes:
        pattern = r"(?<![A-Za-z])" + re.escape(wrong) + r"(?![A-Za-z])"
        if re.search(pattern, text):
            text = re.sub(pattern, right, text)
            applied.append((wrong, right))
    return text, applied


def fix_terms(text: str, cfg, client=None) -> tuple[str, list[tuple[str, str]], dict]:
    """Ask for the pairs, apply them, and report the Latin share before and after."""
    before = latin_share(text)
    pairs: list[tuple[str, str]] = []
    if client is None:
        try:
            from google import genai

            client = genai.Client(api_key=cfg.gemini_api_key,
                                  http_options={"api_version": "v1beta"})
        except Exception:                # noqa: BLE001 - no client, no replacement
            log.exception("no client for the term pass")
            return text, [], {"latin_before": round(before, 1), "latin_after": round(before, 1)}

    models = [m for m in (getattr(cfg, "repair_model", ""), "gemini-2.5-flash",
                          getattr(cfg, "summary_model", "")) if m]
    for model in models:
        for attempt in range(3):
            try:
                response = client.models.generate_content(model=model, contents=[PROMPT, text])
                pairs = parse_pairs(getattr(response, "text", "") or "")
                log.info("term pass answered by %s on attempt %d", model, attempt + 1)
                break
            except Exception as exc:     # noqa: BLE001 - a busy model is not a lost pass
                log.warning("term pass with %s failed (%s) - trying again", model, str(exc)[:120])
                time.sleep(3 * (attempt + 1))
        if pairs:
            break

    out, applied = apply(text, pairs)
    after = latin_share(out)
    stats = {"terms": len(applied), "latin_before": round(before, 1), "latin_after": round(after, 1)}
    if after < 25:
        log.warning("Latin share is %.1f%% after the term pass - the lecture still holds "
                    "English in Arabic letters", after)
    return out, applied, stats
