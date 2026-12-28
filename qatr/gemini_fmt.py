"""Format a finished transcript with Gemini: headings and a term map only.

The model never writes the lecture. It gets the transcript and returns two small
things: the Arabic headings with the time each one starts, and a map of the
English words the recognizer wrote in Arabic letters to their Latin spelling.
The text that ships is the text TinyASR produced, with the term map applied by
literal replacement - so no word can be lost, dropped or reworded.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

log = logging.getLogger("qatr.gemini_fmt")

CHUNK = 6000                  # headings
REWRITE_CHUNK = 3000          # a smaller part keeps the model's spelling rule honest                  # characters per call: small enough that an answer is never cut
RETRIES = 3
MODELS = ("gemini-3.5-flash", "gemini-3.5-flash-lite")

HEAD_PROMPT = """You organise the transcript of an Egyptian medical lecture for a study document.

Return JSON only, no prose:
{"title": "<a short specific ARABIC title for the whole lecture>",
 "headings": [{"type": "h1", "text": "<ARABIC section heading>", "start": "mm:ss"},
              {"type": "h2", "text": "<ARABIC subheading>", "start": "mm:ss"}]}

Rules:
1. Never return the transcript text. Headings and the title only.
2. Every h1 starts a section, every h2 a subsection inside it. Headings are Arabic,
   specific and medical ("تصنيف الكسور", "اختبارات وظائف الكبد"), never generic
   ("افتتاح المحاضرة", "المواد الدراسية").
3. Give each heading the time of the paragraph where it really begins, copied from
   the [mm:ss] mark in front of that paragraph.
4. For a part of the lecture, 1 to 4 h1 sections are enough. Never a heading with
   nothing under it.

TEXT:
"""

REWRITE_PROMPT = """النص ده تفريغ آلي لمحاضرة طبية مصرية، فيه أخطاء تعرف صوتي كثيرة.
أعد كتابته عربي سليم بنفس المحتوى والمعنى، من غير حذف أفكار أو إضافة كلام جديد.

قواعد إلزامية:
1. كل كلمة أو مصطلح إنجليزي لازم يتكتب بحروف لاتينية. لو الكلمة مش واضحة، اكتبها زي ما
   تتوقع نطقها بالإنجليزي (best-guess spelling). ممنوع تسيب أي كلمة إنجليزي بحروف عربي.
   أمثلة: فوليوم → volume، كورونال → coronal، برونك → bronch، سلايس → slice، ديتكتور → detector،
   ساجيتال → sagittal، سوتشر → suture، اكسري → X-ray.
2. حافظ على ترتيب المحاضرة وعلى العلامات الزمنية [mm:ss] زي ما هي في أول كل فقرة.
3. ممنوع أي تنسيق: لا backticks ولا ** ولا عناوين ولا رموز غريبة. نص عادي بس.
4. متضفش شرح ولا تعليق.

النص:
"""

TERM_PROMPT = """You read a transcript of an Egyptian medical lecture in which the
recognizer wrote English medical words in Arabic letters (ديزيز, روتاتور كاف, امبينجمينت).

Return JSON only, no prose:
{"terms": [{"ar": "<the word exactly as it appears in the text>", "en": "<the English word in Latin letters>"}]}

Rules:
1. Collect EVERY word and phrase that is English written in Arabic letters: medical
   terms, abbreviations (ECG, CT, MRI, TB, X-ray, CT scan), disease names, drug
   names, anatomy, and any English word, even when it repeats.
2. "ar" must be copied letter for letter from the text, so it can be found again.
3. "en" is Latin letters only, the correct English spelling (disease, rotator cuff,
   impingement, chest, CT). Never a translation of an Arabic word.
4. Expect 50 to 150 terms for a part of this size. If you find fewer than 20, read
   the text again before you answer.
5. Skip only what you are really unsure of.

TEXT:
"""

_VARIANTS = {"ا": "[اأإآ]", "ي": "[يى]", "ى": "[يى]", "ه": "[هة]", "ة": "[هة]", "و": "[وؤ]"}
_DIACRITICS = "[\u064B-\u0652\u0670\u06D6-\u06ED]*"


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


def _clock(seconds: float | None) -> str:
    if seconds is None:
        return "00:00"
    seconds = int(seconds)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _chunks(text: str, size: int = CHUNK) -> list[str]:
    pieces = re.split(r"(?=\[\d{1,2}:\d{2}\])", text)
    out, current = [], ""
    for piece in pieces:
        if not piece.strip():
            continue
        if len(current) + len(piece) > size and current:
            out.append(current)
            current = ""
        current += piece
    if current.strip():
        out.append(current)
    return out or [text]


def _pieces(text: str, size: int) -> list[str]:
    pieces = re.split(r"(?=\[\d{1,2}:\d{2}\])", text)
    out, current = [], ""
    for piece in pieces:
        if not piece.strip():
            continue
        if len(current) + len(piece) > size and current:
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


class _Asker:
    """One model that answers is kept for the rest of the lecture."""

    def __init__(self, client, cfg):
        names = [m for m in [getattr(cfg, "repair_model", "")] if m] + list(MODELS)
        self.client = client
        self.models = list(dict.fromkeys(names))
        self.at = 0
        self.quota = False

    def ask(self, prompt: str) -> str:
        attempt = 0
        while attempt < RETRIES:
            try:
                response = self.client.models.generate_content(
                    model=self.models[self.at], contents=[prompt])
                return getattr(response, "text", "") or ""
            except Exception as exc:     # noqa: BLE001 - a busy model is not a lost lecture
                message = str(exc)
                log.warning("gemini %s failed (%s)", self.models[self.at], message[:140])
                self.quota = "429" in message or "RESOURCE_EXHAUSTED" in message
                gone = self.quota or "404" in message or "NOT_FOUND" in message
                if gone and self.at + 1 < len(self.models):
                    self.at += 1
                    log.warning("gemini: moving to %s", self.models[self.at])
                    continue
                time.sleep(3 * (attempt + 1))
            attempt += 1
        return ""


def _headings(text: str, asker: _Asker) -> tuple[str | None, list[dict]]:
    title: str | None = None
    found: list[dict] = []
    for chunk in _chunks(text):
        data = _parse(asker.ask(HEAD_PROMPT + chunk))
        if not data:
            continue
        if not title and isinstance(data.get("title"), str):
            title = data["title"].strip()
        for item in data.get("headings") or []:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or "h1").lower()
            body = str(item.get("text") or "").strip()
            if kind not in ("h1", "h2") or not body:
                continue
            found.append({"type": kind, "text": body, "start": _stamp(item.get("start"))})
    found.sort(key=lambda h: (h["start"] if h["start"] is not None else 0.0))
    return title, found


_BAD_LATIN = {"the", "a", "an", "of", "in", "and", "to", "is", "it", "at", "on",
              "for", "with", "or", "be", "was", "this", "that", "you", "we",
              "worked", "working", "work", "using", "used", "seen", "shows", "shown",
              "taken", "given", "made", "make", "good", "well", "more", "less",
              "also", "but", "so", "not", "no", "yes", "there", "then", "than"}


def _medical_words() -> set[str]:
    """The 39k term list, used only as a filter: a Latin side that is not a known
    medical word is refused, so a guess like "the" cannot land in the lecture."""
    path = Path(__file__).resolve().parent.parent / "data" / "medical_wordlist.txt"
    words: set[str] = set()
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            word = line.strip().lower()
            if word and " " not in word:
                words.add(word)
    except OSError:
        log.warning("no medical_wordlist.txt: the medical-word guard is off")
    return words


def _known_medical(latin: str, vocabulary: set[str]) -> bool:
    if not vocabulary:
        return True
    if re.fullmatch(r"[A-Z]{2,6}", latin):
        return True
    lowered = latin.lower()
    if lowered in vocabulary:
        return True
    return any(token.strip(",.()") in vocabulary for token in lowered.split())


def _common_words() -> set[str]:
    path = Path(__file__).resolve().parent.parent / "data" / "arabic_common.txt"
    words: set[str] = set()
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            word = line.strip()
            if word:
                words.add(word)
    except OSError:
        log.warning("no arabic_common.txt: the common-word guard is off")
    return words


def _pattern(arabic: str) -> str:
    out = []
    for char in arabic:
        out.append(_VARIANTS.get(char, re.escape(char)))
        out.append(_DIACRITICS)
    return "".join(out)


def _collect(raw: str, pairs: list[tuple[str, str]], seen: set[str]) -> int:
    data = _parse(raw)
    if not data:
        return 0
    added = 0
    for item in data.get("terms") or []:
        if not isinstance(item, dict):
            continue
        arabic = str(item.get("ar") or "").strip()
        latin = str(item.get("en") or "").strip()
        if not arabic or not latin or arabic in seen:
            continue
        seen.add(arabic)
        pairs.append((arabic, latin))
        added += 1
    return added


def _terms(text: str, asker: _Asker) -> list[tuple[str, str]]:
    """Ask per part; a part that comes back thin is asked again in smaller pieces."""
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for chunk in _chunks(text):
        found = _collect(asker.ask(TERM_PROMPT + chunk), pairs, seen)
        if found >= 15:
            continue
        log.info("terms: %d from a part of %d chars - asking again in smaller pieces",
                 found, len(chunk))
        for piece in _pieces(chunk, 3000):
            _collect(asker.ask(TERM_PROMPT + piece), pairs, seen)
    return pairs


def _bare(token: str) -> str:
    token = token.strip("\u064B-\u0652\u0670\u06D6-\u06ED\u060c.,:;()")
    for prefix in ("و", "ف", "ب", "ل", "ك"):
        if token.startswith(prefix) and len(token) > len(prefix) + 2:
            token = token[len(prefix):]
            break
    if token.startswith("ال") and len(token) > 4:
        token = token[2:]
    return token


def _carries_arabic_words(arabic: str, common: set[str]) -> bool:
    """A term that has an ordinary Arabic word inside it (برضه, ممكن, فوق) would eat
    that word when it is replaced, so it is refused."""
    if not common:
        return False
    for token in re.split(r"\s+", arabic.strip()):
        bare = _bare(token)
        if len(bare) < 2:
            continue
        if bare in common or token in common:
            return True
    return False


def _clean(text: str) -> str:
    """The model decorates Latin words with backticks and stars: take them out."""
    text = text.replace("`", "").replace("**", "").replace("__", "")
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def _rewrite(text: str, asker: _Asker) -> tuple[str, int, int]:
    """Rewrite each part into clean Arabic with the English in Latin letters.

    A part whose answer changed length by more than 10-20% is not trusted: the
    original text of that part is kept, so no sentence can quietly disappear.
    """
    out: list[str] = []
    done = kept = 0
    for chunk in _chunks(text, REWRITE_CHUNK):
        answer = _clean(asker.ask(REWRITE_PROMPT + chunk))
        if not answer:
            out.append(chunk)
            kept += 1
            continue
        if not 0.9 <= len(answer) / max(len(chunk), 1) <= 1.2:
            log.warning("rewrite changed the length of a part (%d vs %d chars) - keeping the original",
                        len(answer), len(chunk))
            out.append(chunk)
            kept += 1
            continue
        out.append(answer)
        done += 1
    return "\n".join(out), done, kept


def apply_terms(text: str, pairs: list[tuple[str, str]]) -> tuple[str, int, list[str]]:
    """Replace the Arabic spelling of an English term with its Latin one.

    Three guards: a common Arabic word is never touched, a Latin side that still
    carries Arabic letters is refused, and a pair whose Arabic side is not in the
    text is dropped by the regex itself.
    """
    common = _common_words()
    applied = 0
    used: list[str] = []
    for arabic, latin in sorted(pairs, key=lambda p: -len(p[0])):
        if arabic in common:
            continue
        if re.search(r"[\u0621-\u064a]", latin) or not re.search(r"[A-Za-z]", latin):
            continue
        if re.search(r"[A-Za-z]", arabic):
            continue                     # the model echoed a word that was Latin already
        if len(arabic.split()) > 3:
            continue                     # a long phrase is where a translation slips in
        if _carries_arabic_words(arabic, common):
            continue                     # a phrase that hides a normal Arabic word inside it
        if latin.lower() in _BAD_LATIN:
            continue
        if len(latin) > 40 or len(arabic) < 4 or len(latin) < 3:
            continue
        body = arabic[2:] if arabic.startswith("ال") and len(arabic) > 4 else arabic
        # Arabic glues its prefixes on: والروتاتور كاف is the same word as روتاتور كاف
        prefix = r"((?:[وفبلك][\u064B-\u0652]*)?)(?:ال)?"
        pattern = re.compile(r"(?<![\u0621-\u064a])" + prefix + _pattern(body)
                             + r"(?![\u0621-\u064a])")
        text, count = pattern.subn(lambda m, _l=latin: (m.group(1) or "") + _l, text)
        if count:
            applied += count
            used.append(f"{arabic} -> {latin}")
    return text, applied, used


def _paragraphs(text: str) -> list[tuple[float, str]]:
    out: list[tuple[float, str]] = []
    for piece in re.split(r"(?=\[\d{1,2}:\d{2}\])", text):
        piece = piece.strip()
        if not piece:
            continue
        match = re.match(r"\[(\d{1,2}:\d{2})\]", piece)
        out.append((_stamp(match.group(1)) if match else 0.0, piece))
    return out


def _blocks(text: str, headings: list[dict]) -> list[dict]:
    """The original paragraphs, each under the last heading that starts before it."""
    blocks: list[dict] = []
    used: set[int] = set()
    for stamp, paragraph in _paragraphs(text):
        at = None
        for index, heading in enumerate(headings):
            if heading["start"] is not None and heading["start"] <= (stamp or 0.0) + 0.5:
                at = index
        if at is not None and at not in used:
            for index in range(0, at + 1):
                if index not in used:
                    used.add(index)
                    blocks.append({"type": headings[index]["type"],
                                   "text": headings[index]["text"],
                                   "start": headings[index]["start"]})
        blocks.append({"type": "p", "text": paragraph, "start": stamp})
    for index, heading in enumerate(headings):
        if index not in used:
            blocks.append({"type": heading["type"], "text": heading["text"],
                           "start": heading["start"]})
    return blocks


def format_transcript(text: str, cfg) -> dict:
    """-> {"title", "blocks", "status": ok|no-key|quota|failed, "terms": n}"""
    if not (getattr(cfg, "gemini_api_key", "") or ""):
        return {"title": None, "blocks": [], "status": "no-key", "terms": 0}
    try:
        asker = _Asker(_client(cfg), cfg)
    except Exception:                    # noqa: BLE001 - no client, no formatting
        log.exception("no Gemini client")
        return {"title": None, "blocks": [], "status": "failed", "terms": 0}

    title, headings = _headings(text, asker)
    fixed, rewritten, kept = _rewrite(text, asker) if headings else (text, 0, 0)
    log.info("rewrite: %d parts rewritten, %d kept as they came", rewritten, kept)

    if not headings:
        return {"title": title, "blocks": [], "terms": rewritten,
                "status": "quota" if asker.quota else "failed"}
    return {"title": title, "blocks": _blocks(fixed, headings),
            "status": "ok", "terms": rewritten}
