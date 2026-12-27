"""Put English medical words back in Latin letters, with no API at all.

A local recognizer writes what the speaker sounds like, so a physiotherapy or
radiology lecture comes out with "الديسيز" for *disease* and "الروتيتر كاف" for
*rotator cuff*. The cloud engines are handed a vocabulary prompt and get this
right; the local engine cannot, and the curated list in `medical_terms.json`
only covers the spellings somebody wrote down by hand.

This module closes that gap locally, with two independent tests:

* **the shape.** Every English term is transliterated into Arabic by rules
  (p is ب, th is ث, tion is شن, a silent vowel may vanish), which gives the
  spellings the recognizer plausibly wrote: *chest* -> تشيست, *tube* -> تيوب.
  A word is rewritten when it is that spelling, within one letter;
* **the consonants.** Every term and every Arabic word is also reduced to a
  consonant key by letter class (س/ص/ث/ز are one class, ب is B, ف is F).
  *disease* and "الديسيز" both come out `DSS`, so the vowel the recognizer
  chose stops mattering. This is what carries the longer terms.

Either test can accept a word, and both are deliberately strict: a four-letter
key has to be almost exact, and an ordinary Arabic word (data/arabic_stop.txt)
is never touched. Nothing is invented - the only thing this module can ever
write is an English term that is already in the lexicon.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .terms import TermHit, Vocabulary, normalize_arabic

STOP_PATH = Path(__file__).resolve().parent.parent / "data" / "arabic_stop.txt"

# --------------------------------------------------------------------- Arabic

_AR_CLASS = {
    "ب": "B", "پ": "B",
    "ت": "T", "ط": "T",
    "د": "D", "ض": "D",
    "ك": "K", "ق": "K",
    "ج": "G", "چ": "C", "گ": "G",
    "ف": "F", "ڤ": "F",
    "ث": "S", "س": "S", "ص": "S", "ز": "S", "ذ": "S", "ظ": "S",
    "ش": "X",
    "ح": "H", "ه": "H", "خ": "H",
    "ر": "R", "ل": "L", "م": "M", "ن": "N",
    "غ": "G",
    # vowels, glides and hamza carry no consonant: dropping them on both sides
    # is what makes "سوتشر" and *suture* comparable
    "ا": "", "و": "", "ي": "", "ى": "", "ة": "", "ء": "", "ئ": "", "ؤ": "", "ع": "",
}

_ARTICLES = ("وال", "بال", "كال", "فال", "لل", "ال")

_AR_STOP = {
    "اللي", "يعني", "عشان", "علشان", "كده", "كدا", "مش", "بقى", "بقي", "خلاص",
    "طيب", "بص", "شوف", "قال", "يقول", "كلام", "حاجة", "حاجه", "شوية", "شويه",
    "أوي", "اوي", "جدا", "برضو", "كمان", "تاني", "تانيين", "دلوقتي", "النهارده",
    "امبارح", "بكرة", "بكره", "ساعة", "ساعه", "دقيقة", "دقيقه", "محاضرة", "محاضره",
    "دكتور", "دكتورة", "طالب", "طلبة", "شباب", "سؤال", "سؤالين", "امتحان",
    "الجزء", "الصفحة", "صفحة", "المعنى", "معنى", "الكلمة", "كلمة", "جملة",
    "الحالة", "حالة", "المرض", "مرض", "العلاج", "علاج", "الأشعة", "اشعة",
    "العملي", "عملي", "الفاينل", "فاينل", "الشغل", "شغل", "الوقت", "وقت",
    "أساسي", "اساسي", "مهم", "صعب", "ساهل", "واضح", "فاهم", "فاهمين",
    "عايز", "عاوز", "محتاج", "لازم", "ممكن", "ينفع", "بيقول", "بتقول", "بتاع",
    "بتاعت", "بتاعه", "حضرتك", "أستاذ", "استاذ", "باشا",
}


def _load_stop(path: Path = STOP_PATH) -> set[str]:
    words: set[str] = set()
    if not path.exists():
        return words
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        word = normalize_arabic(line)
        if word:
            words.add(word)
    return words


_STOP = _load_stop() | {normalize_arabic(w) for w in _AR_STOP}


def _strip_article(word: str) -> str:
    for article in _ARTICLES:
        if word.startswith(article) and len(word) > len(article) + 2:
            return word[len(article):]
    return word


def is_arabic_word(word: str) -> bool:
    """True when this is an ordinary Arabic word, never a term in disguise."""
    norm = normalize_arabic(word)
    if not norm:
        return True
    if norm in _STOP:
        return True
    return _strip_article(norm) in _STOP


def ar_key(word: str) -> str:
    """The consonant key of one Arabic word."""
    word = normalize_arabic(word)
    word = re.sub(r"[^\u0621-\u064a]", "", word)
    if not word:
        return ""
    word = _strip_article(word)
    return "".join(_AR_CLASS.get(ch, "") for ch in word)


def ar_shape(word: str) -> str:
    """The Arabic word as the recognizer would have spelled it, article off."""
    word = normalize_arabic(word)
    word = re.sub(r"[^\u0621-\u064a]", "", word)
    return _strip_article(word)


# -------------------------------------------------------------------- English

_EN_RULES = [
    ("tion", "شن"), ("sion", "شن"), ("cious", "شس"), ("tious", "شس"),
    ("ph", "ف"), ("sh", "ش"), ("ch", "تش"), ("th", "ث"), ("ck", "ك"),
    ("qu", "كو"), ("wh", "و"), ("gh", ""), ("kn", "ن"), ("ps", "س"),
    ("ough", ""), ("augh", ""),
]

# What each English letter may become. The first option is the usual one; the
# rest are the choices the recognizer actually made in the lectures.
_AR_OPTIONS = {
    "b": ["ب"], "p": ["ب"], "t": ["ت"], "d": ["د"], "k": ["ك"], "c": ["ك", "س"],
    "g": ["ج"], "j": ["ج"], "f": ["ف"], "v": ["ف"], "s": ["س", "ز"],
    "z": ["ز", "س"], "h": ["ه", ""], "r": ["ر"], "l": ["ل"], "m": ["م"],
    "n": ["ن"], "w": ["و", ""], "y": ["ي", ""], "x": ["كس"],
    "a": ["ا", ""], "e": ["ي", ""], "i": ["ي", ""], "o": ["و", ""], "u": ["و", "يو"],
}

# How a letter is said when the term is an abbreviation: CT is "سي تي".
_LETTER_NAMES = {
    "a": "اي", "b": "بي", "c": "سي", "d": "دي", "e": "اي", "f": "اف",
    "g": "جي", "h": "اتش", "i": "اي", "j": "جي", "k": "كيه", "l": "ال",
    "m": "ام", "n": "ان", "o": "او", "p": "بي", "q": "كيو", "r": "ار",
    "s": "اس", "t": "تي", "u": "يو", "v": "في", "w": "دبليو", "x": "اكس",
    "y": "واي", "z": "زد",
}

_EN_CLASS = {
    "b": "B", "t": "T", "d": "D", "k": "K", "g": "G", "f": "F", "s": "S",
    "x": "X", "h": "H", "r": "R", "l": "L", "m": "M", "n": "N",
    "a": "", "e": "", "i": "", "o": "", "u": "", "w": "", "y": "", "c": "K",
}

_EN_GLUE = {"of", "the", "and", "in", "to"}

_VOWELS = "aeiou"


def en_key(term: str) -> str:
    """The consonant key of an English word, by how it is pronounced here."""
    word = term.lower()
    word = re.sub(r"[^a-z]", "", word)
    for old, new in _EN_RULES:
        word = word.replace(old, new)
    word = re.sub(r"c(?=[ei])", "s", word)   # cervical is an S, carpal a K
    if word.endswith("mb"):
        word = word[:-1]
    return "".join(_EN_CLASS.get(ch, "") for ch in word)


def ar_shapes(term: str) -> set[str]:
    """The Arabic spellings this term plausibly comes out as."""
    word = term.lower().strip()
    if re.fullmatch(r"[a-z]{1,4}", word) and word.upper() == term.strip().upper() and len(word) <= 3:
        # an abbreviation: CT, MRI, XR
        letters = " ".join(_LETTER_NAMES.get(ch, ch) for ch in word)
        return {normalize_arabic(letters), normalize_arabic(letters.replace(" ", ""))}
    word = re.sub(r"[^a-z]", "", word)
    if not word:
        return set()
    # a doubled letter is one sound
    word = re.sub(r"([a-z])\1+", r"\1", word)
    pieces: list[list[str]] = []
    i = 0
    while i < len(word):
        for old, new in _EN_RULES:
            if word.startswith(old, i):
                pieces.append([new])
                i += len(old)
                break
        else:
            options = _AR_OPTIONS.get(word[i], [word[i]])
            pieces.append(list(options))
            i += 1
    if not pieces:
        return set()
    base = [options[0] for options in pieces]
    shapes = {"".join(base)}
    # the alternatives, one position at a time: enough to cover the spelling
    # choices without enumerating every combination
    for index, options in enumerate(pieces):
        for alternative in options[1:]:
            variant = list(base)
            variant[index] = alternative
            shapes.add("".join(variant))
    shapes.add("".join(options[-1] for options in pieces))
    return {normalize_arabic(s) for s in shapes if s}


def _levenshtein(a: str, b: str, cap: int) -> int:
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        best = i
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            value = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
            current.append(value)
            best = min(best, value)
        if best > cap:
            return cap + 1
        previous = current
    return previous[-1]


def _cap(length: int) -> int:
    if length <= 5:
        return 1
    if length <= 8:
        return 2
    return 3


def _score(a: str, b: str) -> float:
    """0..1 similarity of two strings, edit distance with a length-scaled cap."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    limit = _cap(min(len(a), len(b)))
    if abs(len(a) - len(b)) > limit:
        return 0.0
    distance = _levenshtein(a, b, limit)
    if distance > limit:
        return 0.0
    return 1.0 - distance / max(len(a), len(b))


# -------------------------------------------------------------------- matching

# Precision first: a rewrite has to be a near certainty to happen at all.
MIN_KEY = 4               # a consonant key shorter than this needs an exact match
MIN_KEY_EXACT = 3         # three consonants are enough when nothing is fuzzy
MIN_SHAPE = 4             # a transliteration shorter than this is a collision
SHAPE_FLOOR = 0.82        # similarity a transliteration needs, long word
SHAPE_FLOOR_MID = 0.85    # five or six letters
SHAPE_FLOOR_SHORT = 0.95  # four letters or fewer
KEY_FLOOR = 0.87
KEY_FLOOR_LONG = 0.80
KEY_FLOOR_SHORT = 0.95


@dataclass(frozen=True)
class Term:
    en: str
    keys: tuple[str, ...]
    shapes: tuple[frozenset[str], ...]
    joined: str


class Lexicon:
    """Two indexes: exact spellings for every term, sound for the curated ones.

    With tens of thousands of words, a near-match against all of them would be
    both slow and wrong. So the big list is matched only on a generated spelling
    (exact), and the curated terms - the ones somebody chose for this work - are
    also matched by consonant sound.
    """

    def __init__(self, terms: list[str], curated: int | None = None):
        self.by_words: dict[int, list[Term]] = {}
        self.exact: dict[str, Term] = {}
        self.curated: list[Term] = []
        self.curated_by_len: dict[int, list[Term]] = {}
        self.max_words = 1
        seen: set[str] = set()
        limit = len(terms) if curated is None else max(0, curated)
        for position, raw in enumerate(terms):
            name = raw.strip()
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            words = [w for w in re.split(r"[\s-]+", name) if w]
            content = [w for w in words if w.lower() not in _EN_GLUE]
            keys = tuple(k for k in (en_key(w) for w in content) if k)
            shapes = tuple(frozenset(ar_shapes(w)) for w in content)
            if not keys or not all(shapes):
                continue
            if len(keys) == 1 and len(keys[0]) < 2:
                continue
            term = Term(en=name, keys=keys, shapes=shapes, joined="".join(keys))
            if len(keys) > 1:
                self.by_words.setdefault(len(keys), []).append(term)
                self.max_words = max(self.max_words, len(keys))
            else:
                for shape in shapes[0]:
                    self.exact.setdefault(shape, term)
            if position < limit:
                self.curated.append(term)
                self.max_words = max(self.max_words, len(keys))
                for shape in shapes[0]:
                    self.curated_by_len.setdefault(len(shape), []).append(term)

    @classmethod
    def from_vocabulary(cls, vocab: Vocabulary) -> "Lexicon":
        return cls(list(vocab.english), curated=getattr(vocab, "curated_count", None))

    @staticmethod
    def _by_shape(got: str, term: Term, index: int) -> float:
        best = 0.0
        for shape in term.shapes[index]:
            if got == shape:
                return 1.0
            best = max(best, _score(got, shape))
        return best

    @staticmethod
    def _by_key(got: str, term: Term, index: int, length: int) -> float:
        want = term.keys[index]
        if len(want) >= 3 and len(got) >= 3 and want[0] != got[0]:
            return 0.0
        shapes = term.shapes[index]
        shortest = min(len(s) for s in shapes)
        longest = max(len(s) for s in shapes)
        if length < 0.55 * shortest or length > 1.6 * longest + 2:
            return 0.0
        return _score(got, want)

    def _exact_hit(self, shape: str) -> Term | None:
        term = self.exact.get(shape)
        if term is not None:
            return term
        return None

    def lookup(self, words: list[str]) -> tuple[Term, float, str] | None:
        size = len(words)
        shapes = [ar_shape(w) for w in words]
        keys = [ar_key(w) for w in words]
        if not all(shapes) or not all(keys):
            return None
        if size == 1:
            term = self._exact_hit(shapes[0])
            if term is not None:
                return term, 1.0, "shape"
        best: tuple[float, Term, str] | None = None
        for term in self._candidates(size, keys, shapes):
            shape_score = 0.0
            key_score = 0.0
            ok_shape = True
            ok_key = True
            for index in range(size):
                if ok_shape:
                    value = self._by_shape(shapes[index], term, index)
                    length = len(shapes[index])
                    floor = SHAPE_FLOOR_SHORT if length <= 4 else (
                        SHAPE_FLOOR_MID if length <= 6 else SHAPE_FLOOR)
                    if value < floor:
                        ok_shape = False
                    else:
                        shape_score += value
                if ok_key:
                    value = self._by_key(keys[index], term, index, len(shapes[index]))
                    floor = KEY_FLOOR
                    if len(keys[index]) <= 4:
                        floor = KEY_FLOOR_SHORT
                    elif len(keys[index]) >= 6:
                        floor = KEY_FLOOR_LONG
                    if value < floor:
                        ok_key = False
                    else:
                        key_score += value
                if not ok_shape and not ok_key:
                    break
            if ok_shape:
                score = shape_score / size
                if best is None or score > best[0]:
                    best = (score, term, "shape")
            if ok_key and size > 1:
                score = key_score / size
                if best is None or score > best[0]:
                    best = (score, term, "key")
            elif ok_key and size == 1 and len(keys[0]) >= MIN_KEY:
                if best is None or key_score > best[0]:
                    best = (key_score, term, "key")
        if best is None:
            return None
        return best[1], best[0], best[2]

    def _candidates(self, size: int, keys: list[str], shapes: list[str]):
        """The curated terms worth comparing with this window."""
        if size == 1:
            length = len(shapes[0])
            seen: set[int] = set()
            out = []
            for near in (length, length - 1, length + 1, length - 2, length + 2):
                for term in self.curated_by_len.get(near, ()):
                    if id(term) in seen:
                        continue
                    seen.add(id(term))
                    out.append(term)
            return out
        return self.by_words.get(size, ())


def restore(text: str, vocab: Vocabulary) -> tuple[str, list[TermHit]]:
    """Rewrite Arabic spellings of English terms as the English term."""
    if not text.strip():
        return text, []
    lexicon = _lexicon_for(vocab)
    tokens = text.split()
    out: list[str] = []
    hits: list[TermHit] = []
    i = 0
    while i < len(tokens):
        found = False
        top = min(lexicon.max_words, len(tokens) - i)
        for size in range(top, 0, -1):
            window = tokens[i:i + size]
            if any(any(c.isascii() and c.isalpha() for c in w) for w in window):
                continue
            words = [re.sub(r"[^\u0621-\u064a]", "", w) for w in window]
            if not all(words):
                continue
            if any(is_arabic_word(w) for w in words):
                continue
            hit = lexicon.lookup(words)
            if hit is None:
                continue
            term, _score_used, _how = hit
            lead = re.match(r"^[^\w]*", window[0]).group(0)
            trail = re.search(r"[^\w]*$", window[-1]).group(0)
            out.append(f"{lead}{term.en}{trail}")
            hits.append(TermHit(en=term.en, variant=" ".join(window), position=i))
            i += size
            found = True
            break
        if not found:
            out.append(tokens[i])
            i += 1
    return " ".join(out), hits


_LEXICONS: dict[int, Lexicon] = {}


def _lexicon_for(vocab: Vocabulary) -> Lexicon:
    key = id(vocab)
    lexicon = _LEXICONS.get(key)
    if lexicon is None:
        lexicon = Lexicon.from_vocabulary(vocab)
        _LEXICONS[key] = lexicon
    return lexicon
