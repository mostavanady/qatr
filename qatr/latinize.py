"""Put English scientific terms back into Latin letters.

The transcriber has no developer-instruction channel, so it sometimes writes a
term the lecturer said in English with Arabic letters ("الامبينجمنت سندروم").
This module asks a small text model to *find* such fragments, then applies the
replacement literally, and only when the Arabic fragment really is a phonetic
rendering of the English term. Anything else in the transcript is untouched.
"""
from __future__ import annotations

import difflib
import json
import re

_LETTERS = {
    "ا": "a", "أ": "a", "إ": "a", "آ": "a", "ب": "b", "ت": "t", "ث": "th", "ج": "j",
    "ح": "h", "خ": "kh", "د": "d", "ذ": "dh", "ر": "r", "ز": "z", "س": "s", "ش": "sh",
    "ص": "s", "ض": "d", "ط": "t", "ظ": "z", "ع": "a", "غ": "gh", "ف": "f", "ق": "k",
    "ك": "k", "ل": "l", "م": "m", "ن": "n", "ه": "h", "و": "w", "ي": "y", "ى": "a",
    "ة": "a", "ء": "", "ئ": "y", "ؤ": "w",
}
_DIACRITICS = dict.fromkeys(
    map(ord, "\u064b\u064c\u064d\u064e\u064f\u0650\u0651\u0652\u0653\u0654\u0655\u0670\u0640"), None
)

PROMPT = """You repair Arabic transcripts of medical lectures.

Find every scientific, medical or anatomical term the lecturer said in English that the
transcript got wrong, in either of two ways:
1. written with ARABIC letters as a phonetic rendering, for example "الامبينجمنت سندروم";
2. written in Latin letters but misspelled or garbled, for example "rotater cuff".

Rules:
- Copy the fragment EXACTLY as it appears in the text, including any attached Arabic prefix.
- Give the standard English spelling of that term.
- Never touch ordinary Arabic words, even medical ones the lecturer said in Arabic.
- Never rephrase, translate, summarise or reorder anything. Only these fragments change.
- Skip anything you are not sure about.

Reply with JSON only, no prose:
{"terms": [{"ar": "<arabic fragment>", "en": "<english term>"}]}
If there is nothing to repair, reply {"terms": []}."""


def phonetic(arabic: str) -> str:
    """A rough Latin skeleton of an Arabic fragment, for comparison only."""
    text = arabic.translate(_DIACRITICS)
    text = re.sub(r"^[وفبلك]*ال", "", text)          # والروتي -> روتي
    text = re.sub(r"^[وفبلك]+", "", text)
    out = "".join(_LETTERS.get(ch, "") for ch in text)
    out = out.replace("aa", "a").replace("ee", "i").replace("oo", "u")
    return re.sub(r"[^a-z]", "", out)


def similar(arabic: str, english: str) -> bool:
    """True when the Arabic fragment really sounds like the English term."""
    left = phonetic(arabic)
    right = re.sub(r"[^a-z]", "", english.lower())
    if len(left) < 3 or len(right) < 3:
        return False
    return difflib.SequenceMatcher(None, left, right).ratio() >= 0.55


def parse_terms(raw: str) -> list[tuple[str, str]]:
    match = re.search(r"\{.*\}", raw or "", re.S)
    if not match:
        return []
    try:
        payload = json.loads(match.group(0))
    except ValueError:
        return []
    out: list[tuple[str, str]] = []
    for item in payload.get("terms") or []:
        if not isinstance(item, dict):
            continue
        arabic = str(item.get("ar") or "").strip()
        english = str(item.get("en") or "").strip()
        if arabic and english and re.fullmatch(r"[A-Za-z][A-Za-z \-'’.]*", english):
            out.append((arabic, english))
    return out


def apply(text: str, pairs: list[tuple[str, str]],
          known: list[str] | None = None) -> tuple[str, list[tuple[str, str]]]:
    """Replace only fragments that are present verbatim and phonetically match."""
    allow = {term.lower() for term in (known or [])}
    applied: list[tuple[str, str]] = []
    for fragment, english in pairs:
        if len(fragment) < 4 or fragment not in text:
            continue
        known_term = english.lower() in allow
        if not known_term:
            has_arabic = any("\u0600" <= ch <= "\u06ff" for ch in fragment)
            if has_arabic:
                # an Arabic rendering must sound like the English term
                if not similar(fragment, english):
                    continue
            elif difflib.SequenceMatcher(
                    None, fragment.lower(), english.lower()).ratio() < 0.75:
                continue          # a Latin fragment must be a near-miss spelling
        text = text.replace(fragment, english)
        applied.append((fragment, english))
    return text, applied


def repair(text: str, cfg, client=None,
           known: list[str] | None = None) -> tuple[str, list[tuple[str, str]]]:
    """Ask the small text model to spot Arabic-script terms, then fix them locally."""
    if not text.strip():
        return text, []
    try:
        if client is None:
            from google import genai

            client = genai.Client(api_key=cfg.gemini_api_key,
                                  http_options={"api_version": "v1beta"})
        response = client.models.generate_content(
            model=cfg.summary_model,
            contents=[PROMPT, text[:12000]],
        )
        raw = getattr(response, "text", "") or ""
    except Exception:                     # a failed repair must never cost the lecture
        return text, []
    return apply(text, parse_terms(raw), known)
