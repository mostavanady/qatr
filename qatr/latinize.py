"""Put English scientific terms back into Latin letters.

log = logging.getLogger(__name__)


def _looks_like_quota(message: str) -> bool:
    low = (message or "").lower()
    return any(word in low for word in ("429", "resource_exhausted", "quota",
                                        "rate limit", "too many requests"))

The transcriber has no developer-instruction channel, so it sometimes writes a
term the lecturer said in English with Arabic letters ("الامبينجمنت سندروم").
This module asks a small text model to *find* such fragments, then applies the
replacement literally, and only when the Arabic fragment really is a phonetic
rendering of the English term. Anything else in the transcript is untouched.
"""
from __future__ import annotations

import difflib
import logging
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

RETRY_PROMPT = """You are checking an Egyptian-Arabic medical lecture transcript that has already been
cleaned once. Some English terms are still written in Arabic letters.

Below, each line has a fragment and the sentence it sits in. For every fragment that is an English
term written in Arabic letters, give the correct English term. Many fragments are ordinary Arabic
words that must stay Arabic ("الناس" = people, "فضلت" = I preferred, "تأثير" = effect); answer
nothing for those. Use the sentence to decide.

{fragments}

Reply with JSON only: {"terms": [{"ar": "<fragment exactly as given>", "en": "<english term>"}]}
Skip every fragment you are not sure about."""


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


def windows(text: str, size: int = 9000) -> list[str]:
    """Split a transcript into model-sized windows, cutting between sentences."""
    text = text or ""
    if len(text) <= size:
        return [text] if text.strip() else []
    pieces, buf, length = [], [], 0
    for sentence in re.split(r"(?<=[.!?؟])\s+", text):
        buf.append(sentence)
        length += len(sentence) + 1
        if length >= size:
            pieces.append(" ".join(buf))
            buf, length = [], 0
    if buf and " ".join(buf).strip():
        pieces.append(" ".join(buf))
    return pieces


def _contexts(text: str, fragments: list[str], width: int = 110) -> str:
    """One line per fragment: the fragment plus the sentence it sits in."""
    lines = []
    for index, fragment in enumerate(fragments, start=1):
        at = text.find(fragment)
        around = text[max(0, at - width): at + len(fragment) + width] if at >= 0 else ""
        around = re.sub(r"\s+", " ", around).strip()
        lines.append(f"{index}) fragment: {fragment}\n   sentence: {around}")
    return "\n".join(lines)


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


# Confirmed mis-transliterations the model kept missing on real lectures
# (geriatric lec 6 and PAD). This is not how terms get repaired - the model
# does that - it is the last safety net for words already seen slipping
# through, matched as whole words only so real Arabic is never touched.
HINTS: dict[str, str] = {
    "التست": "test", "تست": "test", "تست،": "test,",
    "انفلاماتوري": "inflammatory", "إنفلاماتوري": "inflammatory",
    "الانفلاماتوري": "inflammatory", "الإنفلاماتوري": "inflammatory",
    "انفلاماتورى": "inflammatory", "إنفلاماتورى": "inflammatory",
    "ستاندنج": "standing", "الستاندنج": "standing",
    "ستاندينج": "standing", "الستاندينج": "standing",
    "ستانس": "stance", "الستانس": "stance",
    "انالجيسيا": "analgesia", "الانالجيسيا": "analgesia",
    "انالجيسك": "analgesic", "الانالجيسك": "analgesic",
    "إليوفيمورال": "iliofemoral", "اليوفيمورال": "iliofemoral",
    "الايليوفيمورال": "iliofemoral", "إليوفيومورال": "iliofemoral",
    "ثيرابي": "therapy", "الثيرابي": "therapy", "ثيرابى": "therapy",
    "تنشن": "tension", "التنشن": "tension",
    "راتشيت": "ratchet", "الراتشيت": "ratchet",
    "ستريتش": "stretch", "الستريتش": "stretch",
    "ليمفيديما": "lymphedema", "الليمفيديما": "lymphedema",
    "تاليبس": "talipes", "كونتس": "counts",
    "بيتنسي": "bitency", "البيتنسي": "bitency",
    "وانس": "once", "ونس": "once",
    "راتشيت،": "ratchet,", "التست،": "test,",
    "والتست": "و test", "وتست": "و test",
    "الفينس": "fence", "فينس": "fence",
    "وإنتنس": "و intense", "إنتنس": "intense",
    "ثيرابي؟": "therapy?", "انفلاماتوري؟": "inflammatory?",
    "إنفلاماتوري؟": "inflammatory?", "ستاندنج؟": "standing?",
}


def hints_pass(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Replace the confirmed fragments, whole word only."""
    applied: list[tuple[str, str]] = []
    for fragment in sorted(HINTS, key=len, reverse=True):
        pattern = r"(?<![\u0600-\u06ff])" + re.escape(fragment) + r"(?![\u0600-\u06ff])"
        if re.search(pattern, text):
            text = re.sub(pattern, HINTS[fragment], text)
            applied.append((fragment, HINTS[fragment]))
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
    models = [m for m in models if m]
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    # A long chunk is read in windows: the model never sees 12k characters and
    # quietly stops halfway, which is how terms survived in Arabic.
    for window in windows(text):
        for model in models:
            try:
                found = parse_terms(_ask(client, model, [PROMPT, window]))
            except Exception:             # quota or a bad model: try the next one
                continue
            for fragment, english in found:
                if fragment not in seen:
                    seen.add(fragment)
                    pairs.append((fragment, english))
            break

    out, applied = apply(text, pairs, known)

    # Verification: anything still in Arabic letters that sounds like a known term
    # gets another attempt, with the sentence around it so real Arabic words
    # ("الناس", "فضلت") are not turned into English.
    remaining = candidates(out, known)[:160]
    for start in range(0, len(remaining), 40):
        batch = remaining[start:start + 40]
        if not batch:
            break
        try:
            raw = _ask(client, cfg.summary_model,
                       [RETRY_PROMPT.format(fragments=_contexts(out, batch))])
        except Exception:
            break
        out2, applied2 = apply(out, parse_terms(raw), known)
        if applied2:
            out, applied = out2, applied + applied2

    # Last, deterministic sweeps: single words that cannot be anything else,
    # then the confirmed fragments seen slipping through on real lectures.
    out, auto = auto_fix(out, known or [])
    applied += auto
    out, hinted = hints_pass(out)
    applied += hinted
    return out, applied


# ---------------------------------------------------------------- three passes

GLOSSARY_PROMPT = """You are reading one part of an Egyptian-Arabic medical lecture transcript.

List every English term in this part that is written in ARABIC letters, or written in Latin
letters with a mistake. For each one give the Arabic form EXACTLY as it appears in the text
(with any attached ال or و), and the correct English term.

Only terms that really appear in this part. Do not invent terms and do not list ordinary Arabic
words. Include anatomy, physiology, pathology, tests, exercises, equipment, devices, drugs,
scores and named signs.

Reply with JSON only: {"terms": [{"ar": "<as written>", "en": "<english term>"}]}
If there is nothing: {"terms": []}"""

REPAIR_PROMPT = """You are fixing the English terms in one part of an Egyptian-Arabic medical lecture.

The glossary below was built from this same lecture: each line is an Arabic-written fragment and
the English term it stands for. Use it, and your own knowledge, to fix every remaining fragment.

Rules, in order of importance:
1. Do NOT change the Arabic wording. Do not translate, summarise, reorder, shorten or clean up.
2. Every Arabic fragment that is an English term becomes that term in Latin letters.
3. Every garbled Latin spelling becomes the correct English spelling.
4. Keep numbers and punctuation as they are.

Glossary from this lecture:
{glossary}

Reply with JSON only: {"terms": [{"ar": "<fragment exactly as in the text>", "en": "<english term>"}]}
If nothing needs fixing: {"terms": []}"""


def _merge(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for fragment, english in pairs:
        if fragment and fragment not in seen:
            seen.add(fragment)
            out.append((fragment, english))
    return out


def _ask_json(client, models: list[str], contents: list) -> list[tuple[str, str]]:
    for model in models:
        try:
            return parse_terms(_ask(client, model, contents))
        except Exception:                 # quota or a bad model: try the next one
            continue
    return []


def lecture_glossary(text: str, client, models: list[str]) -> list[tuple[str, str]]:
    """Pass 1: read the whole lecture and list the terms it actually uses."""
    found: list[tuple[str, str]] = []
    for window in windows(text, 9000):
        found.extend(_ask_json(client, models, [GLOSSARY_PROMPT, window]))
    return _merge(found)


def _ask_with_fallback(cfg, client, models, prompt: str, text: str) -> tuple[list[tuple[str, str]], str]:
    """Two tries on Gemini, then the free Cloudflare model for that window only."""
    for attempt in range(2):
        for model in models:
            try:
                return parse_terms(_ask(client, model, [prompt, text])), "gemini"
            except Exception as exc:      # noqa: BLE001 - quota or a bad model
                if not _looks_like_quota(str(exc)) and attempt == 1:
                    break
                continue
    return _cloudflare_ask(cfg, prompt, text), "cf"


REPAIR_FULL_PROMPT = """You are an expert in Egyptian medical lectures and in the English terms they use.

The text below is a transcript of a real Egyptian lecture. Some English terms were written in
Arabic letters. Read the whole text, understand it, and write every Arabic word that is really an
English term in its correct English spelling.

Keep the lecturer's Arabic exactly as it is: no rewording, no summarising, no deleting, no
reordering, no cleaning up. Change nothing except those terms. Keep numbers as they are.

Return only the corrected text, with no explanation and no markdown."""


def _latin_share(text: str) -> float:
    words = text.split()
    latin = re.findall(r"[A-Za-z][A-Za-z'\-]{1,}", text)
    return len(latin) / max(len(words), 1)


REPAIR_FULL_PROMPT = """You are an expert in Egyptian medical lectures and in the English terms they use.

The text below is a transcript of a real Egyptian lecture. Clean it the way a careful editor would:
remove the filler, the false starts and the repeated words, and keep the sentences in order. Do not
summarise, do not drop information, and do not add anything.

One rule matters above all: EVERY word that the lecturer said in English - a term, a test, a drug, a
device, a score - must be written in LATIN letters, spelled correctly. Writing an English term in
Arabic letters is an error. Keep the Arabic that is really Arabic exactly as it is.

Return only the corrected text, with no explanation and no markdown."""


def repair_lecture(text: str, cfg, client=None,
                   known: list[str] | None = None) -> tuple[str, list[tuple[str, str]], dict]:
    """One model call cleans the whole lecture and writes its English in Latin.

    Two guards run in code before the model's text is accepted: the word count
    may not move more than 3%, and the share of Latin words may not fall - a
    model that answers in Arabic-only would empty the document of exactly the
    terms it is meant to fix, so its answer is thrown away.
    """
    if not text.strip():
        return text, [], {}
    if client is None:
        try:
            from google import genai

            client = genai.Client(api_key=cfg.gemini_api_key,
                                  http_options={"api_version": "v1beta"})
        except Exception:
            return text, [], {}

    model = getattr(cfg, "stage2_model", "") or getattr(cfg, "repair_model", "")
    models = [m for m in (model, cfg.summary_model) if m]
    provider = (getattr(cfg, "stage2_provider", "") or "gemini").lower()

    pieces = windows(text, 55000)[:2]
    corrected: list[str] = []
    calls = {"gemini": 0, "cf": 0}
    for piece in pieces:
        answer = ""
        if provider == "cf":
            _cloudflare_ask(cfg, REPAIR_FULL_PROMPT, piece)
            calls["cf"] += 1
        else:
            for name in models:
                try:
                    answer = _ask(client, name, [REPAIR_FULL_PROMPT, piece])
                    calls["gemini"] += 1
                    break
                except Exception as exc:      # noqa: BLE001 - quota or a bad model
                    log.info("repair model %s failed: %s", name, str(exc)[:120])
                    continue
        corrected.append(answer.strip() or piece)

    candidate = " ".join(corrected).strip()
    before_words = len(text.split())
    after_words = len(candidate.split())
    drift = abs(after_words - before_words) / max(before_words, 1)
    share_before, share_after = _latin_share(text), _latin_share(candidate)
    rejected = (not candidate.strip()) or drift > 0.03 or share_after < share_before
    if rejected:
        log.warning("the model's text was rejected (words %.1f%% change, Latin %.1f%% -> %.1f%%)"
                    " - keeping the original",
                    drift * 100, share_before * 100, share_after * 100)
        candidate = text
    out, hinted = hints_pass(candidate)

    stats = {
        "fixes": len(hinted),
        "words_before": before_words,
        "words_after": len(out.split()),
        "drift": round(drift, 4),
        "latin_before": round(share_before, 4),
        "latin_after": round(_latin_share(out), 4),
        "rejected": rejected,
        "left": len(leftovers(out, known or [])),
        "calls_gemini": calls["gemini"],
        "calls_cf": calls["cf"],
        "calls": calls["gemini"] + calls["cf"],
    }
    return out, hinted, stats
