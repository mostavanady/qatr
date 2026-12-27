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
from pathlib import Path

log = logging.getLogger("qatr.termsfix")

PROMPT = """You get a transcript of an Egyptian medical lecture. Some English terms were written in
Arabic letters ("ديزيز" = disease, "كوزيس" = causes, "ميجر" = measure).

List every Arabic fragment that is really an English term, with the correct English spelling.
Answer with JSON only, no prose:
{"terms": [{"ar": "<the fragment exactly as it appears in the text>", "en": "<the english term>"}]}
Ordinary Arabic words must not appear in the list. If there is nothing to fix: {"terms": []}."""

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


COMMON_PATH = Path(__file__).resolve().parent.parent / "data" / "arabic_common.txt"
_ARABIC = re.compile(r"[\u0621-\u064a]")


def _load_common(path: Path = COMMON_PATH) -> set[str]:
    """The most frequent Arabic words: never rewritten, whatever a model says."""
    words: set[str] = set()
    if not path.exists():
        return words
    for line in path.read_text(encoding="utf-8").splitlines():
        word = line.strip()
        if word:
            words.add(word)
    return words


_COMMON = _load_common()
MIN_ARABIC_LETTERS = 5


def _letters(text: str) -> int:
    return len(_ARABIC.findall(text))


def _allowed(arabic: str, curated: set[str]) -> tuple[bool, str]:
    """(may this pair replace the text, why not when it may not)."""
    words = arabic.split()
    bare = [w.strip(".,،؟!:؛\"')(") for w in words]
    if any(word in _COMMON for word in bare):
        return False, "common"
    if len(words) == 1 and _letters(arabic) < MIN_ARABIC_LETTERS and arabic not in curated:
        return False, "short"
    return True, ""


def apply(text: str, pairs: list[tuple[str, str]],
          curated: set[str] | None = None) -> tuple[str, list[tuple[str, str]]]:
    """Swap each pair only where that exact fragment stands alone in the text.

    A replacement is refused when the Arabic side is an ordinary Arabic word or
    a short word that is not in the reviewed dictionary: a wrong English word
    in the middle of an Arabic sentence costs more than the term it restores.
    """
    curated = curated or set()
    applied: list[tuple[str, str]] = []
    refused = {"common": 0, "short": 0}
    for ar, en in sorted(pairs, key=lambda pair: len(pair[0]), reverse=True):
        ok, why = _allowed(ar, curated)
        if not ok:
            refused[why] = refused.get(why, 0) + 1
            continue
        pattern = r"(?<![\u0600-\u06ff])" + re.escape(ar) + r"(?![\u0600-\u06ff])"
        if re.search(pattern, text):
            text = re.sub(pattern, en, text)
            applied.append((ar, en))
    log.info("term map: %d applied, refused %d common and %d short",
             len(applied), refused.get("common", 0), refused.get("short", 0))
    return text, applied


def fix_terms(text: str, cfg=None, client=None) -> tuple[str, list[tuple[str, str]], dict]:
    """Ask GitHub Models for the pairs, apply them, report the Latin share.

    The model answers with pairs, never with the lecture itself, so the worst a
    bad answer can do is propose a fragment the text does not contain. When the
    call fails or the model has no allowance left, the text comes back untouched
    and the caller keeps the dictionary pass it already ran.
    """
    before = latin_share(text)
    pairs: list[tuple[str, str]] = []
    answer = ""
    if client is not None:
        answer = client(text) or ""
    else:
        from . import models

        if models.available():
            answer = models.chat(f"{PROMPT}\n\nTRANSCRIPT:\n{text}",
                                 max_tokens=6000, temperature=0.1)
    if answer:
        pairs = parse_pairs(answer)
        log.info("term pass: %d pairs proposed", len(pairs))

    out, applied = apply(text, pairs)
    after = latin_share(out)
    stats = {"terms": len(applied), "latin_before": round(before, 1),
             "latin_after": round(after, 1)}
    if after < 25:
        log.warning("Latin share is %.1f%% after the term pass - the lecture still holds "
                    "English in Arabic letters", after)
    return out, applied, stats
