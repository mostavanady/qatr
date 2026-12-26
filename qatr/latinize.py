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

PROMPT = """You repair Arabic transcripts of medical and physiotherapy lectures.

Read the WHOLE transcript and find every term the lecturer said in English that came out wrong:
1. written with ARABIC letters as a phonetic rendering: "الامبينجمنت سندروم" = impingement syndrome,
   "روتيتور كاف" = rotator cuff, "فروزن شولدر" = frozen shoulder, "تندينوباثي" = tendinopathy;
2. written in Latin letters but misspelled: "rotater cuff", "impengment", "supraspinatis".

Work sentence by sentence: the words around a garbled fragment tell you which English term was meant.
Be exhaustive - a term left in Arabic letters is a failure. Include anatomy, physiology, pathology,
tests, exercises, equipment, drugs and named signs.

Rules:
- Copy the fragment EXACTLY as it appears, including any attached Arabic prefix (والـ, بالـ, للـ).
- Give the standard English spelling.
- Never touch ordinary Arabic words, even medical ones the lecturer said in Arabic.
- Never rephrase, translate, summarise or reorder anything.

Reply with JSON only, no prose:
{"terms": [{"ar": "<fragment>", "en": "<english term>"}]}
If there is nothing to repair: {"terms": []}."""

RETRY_PROMPT = """These Arabic fragments in a medical lecture transcript are probably English terms
written in Arabic letters. Give the English term for each one you are sure about.

Fragments: {fragments}

Reply with JSON only: {"terms": [{"ar": "<fragment exactly as given>", "en": "<english term>"}]}
Skip any fragment you are not sure about."""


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


def _ask(client, model: str, contents: list) -> str:
    response = client.models.generate_content(model=model, contents=contents)
    return getattr(response, "text", "") or ""


def leftovers(text: str, known: list[str] | None) -> list[str]:
    """Arabic-script words that still sound like a known English term."""
    terms = known or []
    found: list[str] = []
    for word in re.findall(r"[\u0600-\u06ff]{4,}", text):
        if any(similar(word, term) for term in terms) and word not in found:
            found.append(word)
    return found


def _letters(text: str) -> str:
    return re.sub(r"[^a-z]", "", text.lower())


def _consonants(text: str) -> str:
    """Consonant skeleton with the usual Arabic-to-Latin sound shifts.

    "الامبينجمنت" and "impingement" both collapse to "mbnjmnt", which is what
    makes the match work when the transliteration is loose.
    """
    lowered = text.lower()
    for source, target in (("p", "b"), ("g", "j"), ("c", "k"), ("q", "k"),
                           ("v", "f"), ("x", "ks"), ("th", "t"), ("dh", "d")):
        lowered = lowered.replace(source, target)
    return re.sub(r"[aeiouy]", "", re.sub(r"[^a-z]", "", lowered))


def auto_fix(text: str, known: list[str], threshold: float = 0.82) -> tuple[str, list[tuple[str, str]]]:
    """Replace an Arabic-script word that is unmistakably one known term.

    Deterministic and conservative: it only fires on a single word that sounds
    like one known term far better than anything else, so ordinary Arabic words
    are left alone.
    """
    applied: list[tuple[str, str]] = []
    # Match single words too: "الامبينجمنت" is the head of "impingement syndrome",
    # and replacing it with just "impingement" is the faithful repair.
    candidates: list[str] = []
    for term in known or []:
        candidates.append(term)
        candidates.extend(word for word in re.split(r"[\s\-]+", term) if len(word) >= 4)
    terms = [(term, _consonants(term)) for term in dict.fromkeys(candidates)]
    for word in dict.fromkeys(re.findall(r"[\u0600-\u06ff]{5,}", text)):
        skeleton = _consonants(phonetic(word))
        if len(skeleton) < 4:
            continue
        best, best_score, second = None, 0.0, 0.0
        for term, letters in terms:
            if len(letters) < 4:
                continue
            score = difflib.SequenceMatcher(None, skeleton, letters).ratio()
            if score > best_score:
                best, second = term, best_score
                best_score = score
            elif score > second:
                second = score
        clear = best_score - second >= 0.05
        if best and (best_score >= 0.95 or (best_score >= threshold and clear)):
            text = text.replace(word, best)
            applied.append((word, best))
    return text, applied


def repair(text: str, cfg, client=None,
           known: list[str] | None = None) -> tuple[str, list[tuple[str, str]]]:
    """Sentence-level pass with the strong model, then a verification retry."""
    if not text.strip():
        return text, []
    if client is None:
        try:
            from google import genai

            client = genai.Client(api_key=cfg.gemini_api_key,
                                  http_options={"api_version": "v1beta"})
        except Exception:
            return text, []

    models = [getattr(cfg, "repair_model", "") or "", cfg.summary_model]
    pairs: list[tuple[str, str]] = []
    for model in [m for m in models if m]:
        try:
            pairs = parse_terms(_ask(client, model, [PROMPT, text[:12000]]))
        except Exception:                 # quota or a bad model: try the next one
            continue
        if pairs:
            break

    out, applied = apply(text, pairs, known)

    # Verification: anything still in Arabic letters that sounds like a known term
    # gets one more targeted attempt with a different model.
    remaining = leftovers(out, known)
    if remaining:
        try:
            raw = _ask(client, cfg.summary_model,
                       [RETRY_PROMPT.format(fragments="\n".join(remaining[:40]))])
            out2, applied2 = apply(out, parse_terms(raw), known)
            if applied2:
                out, applied = out2, applied + applied2
        except Exception:
            pass

    # Last, deterministic sweep for single words that cannot be anything else.
    out, auto = auto_fix(out, known or [])
    applied += auto
    return out, applied
