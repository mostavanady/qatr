"""Join per-chunk transcripts without losing or repeating a word.

Chunks are cut inside silence, so normally this is a plain join with a little
whitespace repair. The overlap matcher is the safety net for the case where no
silence was found and a cut landed close to a word: if the end of one chunk and
the start of the next share a run of words, the duplicate run is dropped once.
"""
from __future__ import annotations

import re

_PUNCT = "،.,؛;:!?؟…\"'«»()[]{}ـ"
_WS = re.compile(r"\s+")


def clean(text: str) -> str:
    text = (text or "").replace("\u200f", "").replace("\u200e", "")
    text = _WS.sub(" ", text).strip()
    return text


def _norm_word(word: str) -> str:
    word = word.strip(_PUNCT).lower()
    for mark in "\u064b\u064c\u064d\u064e\u064f\u0650\u0651\u0652\u0670":
        word = word.replace(mark, "")
    if word.startswith("ال") and len(word) > 4:
        word = word[2:]
    return word


def dedupe_join(parts: list[str], max_overlap: int = 16, min_overlap: int = 4) -> str:
    """Concatenate chunk texts, removing a repeated run at each join."""
    out: list[str] = []
    for raw in parts:
        piece = clean(raw)
        if not piece:
            continue
        if not out:
            out.append(piece)
            continue
        prev_words = out[-1].split()
        next_words = piece.split()
        prev_norm = [_norm_word(w) for w in prev_words]
        next_norm = [_norm_word(w) for w in next_words]
        drop = 0
        for size in range(min(max_overlap, len(prev_words), len(next_words)), min_overlap - 1, -1):
            if prev_norm[-size:] == next_norm[:size]:
                drop = size
                break
        if drop:
            piece = " ".join(next_words[drop:])
            if not piece:
                continue
        out.append(piece)
    return clean(" ".join(out))


def paragraphs(text: str) -> list[str]:
    """Split a transcript into readable paragraphs at sentence boundaries."""
    text = clean(text)
    if not text:
        return []
    # The model returns sentences; group them so the PDF does not become a wall.
    sentences = re.split(r"(?<=[.!?؟])\s+", text)
    blocks: list[str] = []
    buf: list[str] = []
    for sentence in sentences:
        buf.append(sentence)
        if len(" ".join(buf)) > 420:
            blocks.append(" ".join(buf))
            buf = []
    if buf:
        blocks.append(" ".join(buf))
    return blocks
