"""Medical vocabulary: two jobs, both conservative.

1. `prompt()` builds the short English term list handed to Whisper as
   `initial_prompt`, which biases recognition toward those terms.
2. `rewrite()` puts English back after Whisper wrote a term in Arabic letters
   ("الروتي تركف" -> "rotator cuff").

The rewrite only ever uses variants a human curated in data/medical_terms.json.
Nothing is guessed from similarity: the spec is explicit that a word must never
be changed just because it looks like a medical term.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TERMS = Path(__file__).resolve().parent.parent / "data" / "medical_terms.json"
# Hand-written English terms for the local engine: they carry no Arabic
# variants, only the term itself (see qatr/lexicon.py for the matching).
DEFAULT_LEXICON = Path(__file__).resolve().parent.parent / "data" / "lexicon_terms.txt"
# Exact Arabic spellings heard on real recordings, per English term.
DEFAULT_VARIANTS = Path(__file__).resolve().parent.parent / "data" / "term_variants.txt"
# A large public list of English medical words (see data/README-terms.md):
# no Arabic variants and no glosses, only the word, so the phonetic matcher has
# thousands of terms to recognise instead of a few hundred.
DEFAULT_WORDLIST = Path(__file__).resolve().parent.parent / "data" / "medical_wordlist.txt"
# Off by default: the public list brings thousands of rare words that collide
# with ordinary Arabic (abada, albizia, amatol) and the wrong conversions cost
# more than the extra reach. The curated terms and the model carry the work.
USE_WORDLIST = False

_AR_DIACRITICS = dict.fromkeys(map(ord, "\u064b\u064c\u064d\u064e\u064f\u0650\u0651\u0652\u0653\u0654\u0655\u0670\u0640"), None)
_TOKEN = re.compile(r"[^\s]+")


def normalize_arabic(text: str) -> str:
    text = text.translate(_AR_DIACRITICS)
    text = text.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    text = text.replace("ى", "ي").replace("ة", "ه").replace("ؤ", "و").replace("ئ", "ي")
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()


@dataclass(frozen=True)
class TermHit:
    en: str
    variant: str
    position: int


def _merge_lexicon(entries: list[dict], path: Path) -> list[dict]:
    """Add the hand-written English terms, keeping the curated variants and
    glosses of any term that is already there."""
    seen = {entry["en"].lower() for entry in entries}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        term, _, gloss = line.partition("|")
        term = term.strip()
        if not term or term.lower() in seen:
            continue
        seen.add(term.lower())
        entries.append({"en": term, "ar": [], "gloss": gloss.strip()})
    return entries


def _merge_variants(entries: list[dict], path: Path) -> list[dict]:
    """Attach exact Arabic spellings from a real recording to their term."""
    by_name = {entry["en"].lower(): entry for entry in entries}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or "|" not in line:
            continue
        term, _, spellings = line.partition("|")
        term = term.strip()
        entry = by_name.get(term.lower())
        if entry is None:
            entry = {"en": term, "ar": [], "gloss": ""}
            entries.append(entry)
            by_name[term.lower()] = entry
        for spelling in spellings.split(";"):
            spelling = spelling.strip()
            if not spelling:
                continue
            for form in (spelling, f"ال{spelling}"):
                if form not in entry["ar"]:
                    entry["ar"].append(form)
    return entries


def _merge_wordlist(entries: list[dict], path: Path) -> list[dict]:
    """Add the big public word list, after everything curated."""
    seen = {entry["en"].lower() for entry in entries}
    for line in path.read_text(encoding="utf-8").splitlines():
        term = line.strip().lower()
        if not term or term in seen:
            continue
        seen.add(term)
        entries.append({"en": term, "ar": [], "gloss": ""})
    return entries


class Vocabulary:
    def __init__(self, terms: list[dict]):
        self.terms = terms
        self.variant_map: dict[str, str] = {}
        self.max_words = 1
        for entry in terms:
            english = entry["en"]
            # the big word list carries no Arabic variants, so its English name
            # must not go into the variant index: that index is matched by
            # sound, and tens of thousands of extra keys make it useless
            spellings = entry.get("ar", []) + ([english] if entry.get("ar") else [])
            for variant in spellings:
                key = normalize_arabic(variant)
                if not key:
                    continue
                self.variant_map.setdefault(key, english)
                self.max_words = max(self.max_words, len(key.split()))
        self.english = [t["en"] for t in terms]
        self.curated_count = len(self.english)
        # A short Arabic gloss, only where the dictionary carries one: the PDF
        # shows it the first time a term appears, and never invents one.
        self.glosses: dict[str, str] = {
            t["en"]: t["gloss"].strip() for t in terms if t.get("gloss")
        }

    @classmethod
    def load(cls, path: Path | str = DEFAULT_TERMS,
             lexicon: Path | str | None = DEFAULT_LEXICON) -> "Vocabulary":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        entries = data["terms"] if isinstance(data, dict) else data
        cleaned = []
        for entry in entries:
            if not entry.get("en"):
                continue
            cleaned.append({"en": entry["en"],
                            "ar": [v for v in entry.get("ar", []) if v.strip()],
                            "gloss": entry.get("gloss", "")})
        if lexicon is not None and Path(lexicon).exists():
            cleaned = _merge_lexicon(cleaned, Path(lexicon))
        if DEFAULT_VARIANTS.exists():
            cleaned = _merge_variants(cleaned, DEFAULT_VARIANTS)
        curated = len(cleaned)
        if USE_WORDLIST and DEFAULT_WORDLIST.exists():
            cleaned = _merge_wordlist(cleaned, DEFAULT_WORDLIST)
        vocab = cls(cleaned)
        # everything before the big list is curated: only those terms are
        # matched by sound, the rest must match a generated spelling exactly
        vocab.curated_count = curated
        return vocab

    def prompt(self, max_chars: int = 850) -> str:
        """Whisper's prompt window is small; a comma list of terms is enough."""
        out: list[str] = []
        used = 0
        for term in self.english:
            if used + len(term) + 2 > max_chars:
                break
            out.append(term)
            used += len(term) + 2
        return ", ".join(out)

    def rewrite(self, text: str) -> tuple[str, list[TermHit]]:
        """Replace curated Arabic variants with the English term. Never guesses.

        Handles the Arabic prefixes that glue onto a term in speech: "والروتي تركف"
        is the same term with a waw, and "بالامبانجمنت" the same with a baa.
        """
        tokens = _TOKEN.findall(text)
        out: list[str] = []
        hits: list[TermHit] = []
        i = 0
        while i < len(tokens):
            matched = False
            for size in range(min(self.max_words, len(tokens) - i), 0, -1):
                window = tokens[i:i + size]
                for prefix, key in _candidate_keys(window):
                    english = self.variant_map.get(key)
                    if english and not _is_english(" ".join(window)):
                        out.append(f"{prefix} {english}".strip())
                        hits.append(TermHit(en=english, variant=" ".join(window), position=i))
                        i += size
                        matched = True
                        break
                if matched:
                    break
            if not matched:
                out.append(tokens[i])
                i += 1
        return " ".join(out), hits

    def detect_english(self, text: str) -> list[str]:
        """Terms the model already produced in English."""
        low = text.lower()
        found = []
        for term in self.english:
            if term.lower() in low and term not in found:
                found.append(term)
        return found


# Longest first: "والجونيوميتر" is a waw plus the article, not a baa prefix.
_PREFIXES = (
    ("وال", "والـ"), ("بال", "بالـ"), ("كال", "كالـ"), ("فال", "فالـ"),
    ("لل", "للـ"), ("ال", "الـ"), ("و", "و"), ("ف", "ف"), ("ب", "بـ"), ("ك", "كـ"), ("ل", "لـ"),
)


def _candidate_keys(window: list[str]):
    """Yield (display prefix, normalized key) for a window of words."""
    yield "", normalize_arabic(" ".join(window))
    first = window[0]
    for prefix, display in _PREFIXES:
        if first.startswith(prefix) and len(first) > len(prefix) + 1:
            rest = [first[len(prefix):]] + window[1:]
            yield display, normalize_arabic(" ".join(rest))
            # the variant may have been stored with the article while the text
            # dropped it, or the other way round
            yield display, normalize_arabic(" ".join(["ال" + rest[0]] + rest[1:]))
            break


def _is_english(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    latin = sum(1 for c in letters if c.isascii())
    return latin / len(letters) > 0.5
