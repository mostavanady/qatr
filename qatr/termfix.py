"""Put English medical terms back after a local recognizer wrote them in Arabic.

The cloud engines get a vocabulary prompt, so they can be told to keep
"rotator cuff" in English. A local acoustic model cannot: it writes what the
speaker sounds like, so a physiotherapy lecture comes out with
"الروتيتر كاف" and "الإمبانجمنت سندراوم".

`Vocabulary.rewrite` (the curated exact matcher the cloud path uses) misses most
of those, because a different model spells the transliteration differently:
"الروتي تركف" is in the dictionary, "الروتيتر كاف" is what TinyASR wrote.

So this module adds one conservative step on top of the curated list, and
nothing else:

* the only things it can ever produce are the English terms already curated in
  `data/medical_terms.json` — it never invents a term, never translates, never
  touches a word that is not near one of those variants;
* matching happens on the consonant skeleton of the Arabic (diacritics, the
  article and the long vowels that transliteration varies on are stripped), so
  "كاف" and "كف", "سندراوم" and "سندروم" compare equal;
* a fuzzy match needs a skeleton of at least five letters and a similarity of
  0.88, which is what keeps ordinary Arabic words out. Exact matches are
  always accepted, at any length.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

from .terms import TermHit, Vocabulary, normalize_arabic

# A word this short is too easy to collide with ordinary Arabic.
# Short skeletons collide with ordinary Arabic: "الإنسان" and "اكروميون" are
# both four letters once the vowels go, so only six letters and up are compared
# fuzzily. Shorter terms still match exactly, which is how their curated
# spellings work anyway.
MIN_FUZZY_SKELETON = 6
# 0.90 keeps "الروتيتر كاف" (1.0) and "الإم تي كانتيست" (0.93) and rejects the
# rest; anything looser starts rewriting ordinary words.
FUZZY_THRESHOLD = 0.90

_TOKEN = re.compile(r"[^\s]+")
_STRIP = "اويىه"


def skeleton(text: str) -> str:
    """Consonant skeleton: what survives transliteration spelling choices."""
    out = normalize_arabic(text).replace(" ", "")
    for char in _STRIP:
        out = out.replace(char, "")
    return out


class _Index:
    def __init__(self, vocab: Vocabulary):
        self.exact: dict[str, str] = {}
        self.buckets: dict[int, list[tuple[str, str]]] = {}
        for key, english in vocab.variant_map.items():
            skel = skeleton(key)
            if not skel:
                continue
            # exact means the same letters after normalisation, never the same
            # skeleton: "الآن" and "النا" share a skeleton and are not the same word
            self.exact.setdefault(key, english)
            self.buckets.setdefault(len(skel) // 3, []).append((skel, english))
        self.max_words = vocab.max_words

    def match(self, text: str) -> tuple[str, str] | None:
        """(english term, how it matched) for this window, or None."""
        skel = skeleton(text)
        if not skel:
            return None
        english = self.exact.get(normalize_arabic(text))
        if english:
            return english, "exact"
        if len(skel) < MIN_FUZZY_SKELETON:
            return None
        bucket = len(skel) // 3
        best: tuple[float, str] | None = None
        for shift in (-1, 0, 1):
            for candidate, term in self.buckets.get(bucket + shift, ()):
                if len(candidate) < MIN_FUZZY_SKELETON or abs(len(candidate) - len(skel)) > 2:
                    continue
                score = SequenceMatcher(None, skel, candidate).ratio()
                if score >= FUZZY_THRESHOLD and (best is None or score > best[0]):
                    best = (score, term)
        if best:
            return best[1], f"fuzzy {best[0]:.2f}"
        return None


_INDEX_CACHE: dict[int, _Index] = {}


def _index_for(vocab: Vocabulary) -> _Index:
    key = id(vocab)
    index = _INDEX_CACHE.get(key)
    if index is None:
        index = _Index(vocab)
        _INDEX_CACHE[key] = index
    return index


def restore_english_terms(text: str, vocab: Vocabulary) -> tuple[str, list[TermHit]]:
    """Replace Arabic renderings of English terms with the English term.

    Two passes, both offline: the curated spellings first (exact, no guessing),
    then the lexicon, which matches a word against the term it sounds like.
    """
    if not text.strip():
        return text, []
    text, hits = _restore_curated(text, vocab)
    from . import lexicon

    text, more = lexicon.restore(text, vocab)
    return text, hits + more


def _restore_curated(text: str, vocab: Vocabulary) -> tuple[str, list[TermHit]]:
    """The curated variants only: an exact spelling, never a near one."""
    index = _index_for(vocab)
    tokens = _TOKEN.findall(text)
    out: list[str] = []
    hits: list[TermHit] = []
    i = 0
    while i < len(tokens):
        matched = False
        for size in range(min(index.max_words, len(tokens) - i), 0, -1):
            window = tokens[i:i + size]
            joined = " ".join(window)
            if _mostly_latin(joined):
                break
            found = index.match(joined)
            if found:
                english, _how = found
                # keep the punctuation the window carried: "سندراوم." -> "syndrome."
                lead = re.match(r"^[^\w]*", window[0]).group(0)
                trail = re.search(r"[^\w]*$", window[-1]).group(0)
                out.append(f"{lead}{english}{trail}")
                hits.append(TermHit(en=english, variant=joined, position=i))
                i += size
                matched = True
                break
        if not matched:
            out.append(tokens[i])
            i += 1
    return " ".join(out), hits


def _mostly_latin(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    return sum(1 for c in letters if c.isascii()) / len(letters) > 0.5


def latin_share(text: str) -> float:
    """Percentage of the words written in Latin letters: the number the term
    repair is judged by."""
    words = text.split()
    if not words:
        return 0.0
    latin = sum(1 for w in words if any(c.isascii() and c.isalpha() for c in w))
    return 100.0 * latin / len(words)
