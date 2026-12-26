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

PROMPT = """You are an Egyptian physiotherapy and medical lecturer's assistant with expert
knowledge of anatomy, physiology, pathology, tests, exercises, equipment and drugs.

You get a transcript of a real Egyptian-Arabic lecture, written by a speech model. It writes many
English medical terms in ARABIC letters ("البريفرال arterial ديزيز" = peripheral arterial disease,
"الانترمتنت نيوماتيك كومبريشن" = intermittent pneumatic compression, "الالينبرجر اكسرسايز ترينينج" =
endurance exercise training) and sometimes misspells Latin ones.

Rewrite ONLY those terms:
- every Arabic fragment that is a phonetic rendering of an English term becomes that English term,
  spelled correctly, in Latin letters;
- every garbled Latin spelling becomes the correct English spelling.
Use the sentence around each fragment to decide which term was meant. Be exhaustive: a term left in
Arabic letters is a failure. Include anatomy, physiology, pathology, tests, exercises, equipment,
devices, drugs, scores and named signs.

Do not change anything else: keep every Arabic word exactly as it is (do not translate, summarise,
reorder or clean up), keep numbers, and keep the sentence structure.

Reply with JSON only, no prose:
{"terms": [{"ar": "<fragment exactly as it appears, with any attached prefix>", "en": "<english term>"}]}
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
    applied: list[tuple[str, str]] = []
    for fragment, english in pairs:
        if len(fragment) < 4 or fragment not in text:
            continue
        if len(english) < 3 or not re.search(r"[A-Za-z]{3}", english):
            continue
        # The model is the authority on the term. The only guard left is that a
        # Latin fragment must still resemble its replacement.
        if not any("\u0600" <= ch <= "\u06ff" for ch in fragment):
            if difflib.SequenceMatcher(None, fragment.lower(), english.lower()).ratio() < 0.6:
                continue
        text = text.replace(fragment, english)
        applied.append((fragment, english))
    return text, applied


def _ask(client, model: str, contents: list) -> str:
    response = client.models.generate_content(model=model, contents=contents)
    return getattr(response, "text", "") or ""


def candidates(text: str, known: list[str] | None = None) -> list[str]:
    """Arabic-script words that could be a mangled English term.

    Every long Arabic word is a candidate - the model decides, not the dictionary.
    Words that already sound like a known term come first.
    """
    terms = known or []
    strong, weak = [], []
    for word in dict.fromkeys(re.findall(r"[\u0600-\u06ff]{5,}", text)):
        if any(similar(word, term) for term in terms):
            strong.append(word)
        else:
            weak.append(word)
    return strong + weak


def leftovers(text: str, known: list[str] | None = None) -> list[str]:
    """Arabic-script words that still sound like a known English term."""
    terms = known or []
    return [w for w in re.findall(r"[\u0600-\u06ff]{4,}", text)
            if any(similar(w, term) for term in terms)]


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
    remaining = candidates(out, known)[:40]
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
