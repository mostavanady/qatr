"""TinyASR: Telegram's own on-device recognizer, running locally.

Why this engine exists: Gemini's free tier is 300 requests a day, which is the
one real ceiling on the QATR bot. TinyASR (GPL-3.0, ~30 MB per language pack,
75 languages including Egyptian Arabic) runs on the CPU of the GitHub runner
itself: no key, no quota, no per-minute cost.

It is a *local* engine, so it needs the built binary and the model files on the
machine. The workflow builds both (cargo + a cached model download); everything
here is the thin adapter that turns audio into the same string the cloud engines
return, so the rest of the pipeline (chunking, terms, PDF/TXT/DOCX/SRT) is
unchanged.

Two things differ from the cloud engines, and both are handled here:

1. No prompt and no vocabulary. TinyASR has no instruction-following: it cannot
   be told "keep medical terms in English". It writes what it hears, so
   "rotator cuff" comes out as "الروتيتر كاف". `termfix` puts the English back
   from the curated dictionary afterwards.
2. Chunking is optional. The file API keeps a sliding window (~2-3 MB of audio
   RAM) so a two-hour lecture needs no chunking at all. The pipeline still
   chunks, because chunk boundaries are what the PDF's section markers use.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .config import Config
from .terms import DEFAULT_TERMS, Vocabulary


class TinyASRError(RuntimeError):
    pass


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


class TinyASREngine:
    """Local TinyASR inference through the `tinyasr-cli` helper binary."""

    name = "tinyasr"
    local = True          # no network: one attempt per piece, never two at once

    def __init__(self, cfg: Config, *_args, **_kwargs):
        self.cfg = cfg
        self.bin = Path(_env("TINYASR_BIN", "/opt/tinyasr/tinyasr-cli"))
        self.model = Path(_env("TINYASR_MODEL", "/opt/tinyasr/ar.tzf"))
        self.vad = Path(_env("TINYASR_VAD", "/opt/tinyasr/silero_vad.onnx"))
        self.para = Path(_env("TINYASR_PARA", "/opt/tinyasr/tinypar.tpar"))
        self.lang = _env("TINYASR_LANG", "ar-EG")
        self.beam = int(_env("TINYASR_BEAM", "4") or 4)
        self.threads = int(_env("TINYASR_THREADS", str(os.cpu_count() or 1)) or 1)
        self.vocab = Vocabulary.load(cfg.terms_file if cfg.terms_file else DEFAULT_TERMS)
        for path, what in ((self.bin, "binary"), (self.model, "model"), (self.vad, "VAD model")):
            if not path.exists():
                raise TinyASRError(f"TinyASR {what} مش موجود: {path}")

    # ------------------------------------------------------------------ audio

    def _to_raw_f32(self, src: Path, dst: Path) -> float:
        """16 kHz mono float32, which is what the library eats. Returns seconds."""
        result = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
             "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", str(dst)],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise TinyASRError(f"ffmpeg: {result.stderr.strip()[:300]}")
        return dst.stat().st_size / 4 / 16000

    # ------------------------------------------------------------- recognise

    def transcribe(self, path: Path, seconds: float, terms: list[str]) -> str:
        path = Path(path)
        with tempfile.TemporaryDirectory(prefix="tinyasr-") as tmp:
            raw = Path(tmp) / "audio.f32"
            self._to_raw_f32(path, raw)
            cmd = [
                str(self.bin),
                "--model", str(self.model),
                "--vad", str(self.vad),
                "--lang", self.lang,
                "--raw", str(raw),
                "--beam", str(self.beam),
                "--threads", str(max(1, self.threads)),
            ]
            if self.para.exists():
                cmd += ["--para", str(self.para)]
            if terms:
                # Biasing is best-effort: the library extracts rare phrases it can
                # encode in its own vocabulary, so cross-script medical terms often
                # do not make it in. termfix is what actually restores them.
                cmd += ["--terms", ",".join(terms[:32])]

            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60 * 90)
            if proc.returncode != 0:
                raise TinyASRError(f"tinyasr-cli {proc.returncode}: {proc.stderr.strip()[-400:]}")
            words = _parse_words(proc.stdout)
            text = _join_words(words)
            if not text.strip():
                raise TinyASRError("tinyasr رجّع تفريغ فاضي للجزء ده")
            from .termfix import restore_english_terms

            restored, _hits = restore_english_terms(text, self.vocab)
            return restored


# --------------------------------------------------------------------- words

def _parse_words(stdout: str) -> list[dict]:
    words: list[dict] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("["):
            continue
        try:
            chunk = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(chunk, list):
            words.extend(w for w in chunk if isinstance(w, dict) and w.get("text"))
    return words


def _join_words(words: list[dict]) -> str:
    """Rebuild the text the way the library's own renderer does.

    `join` marks a word that hangs off the previous one with no space (Khmer
    syllables, Chinese characters). Arabic and English never set it, but honour
    it anyway so a mixed lecture stays correct.
    """
    out: list[str] = []
    for word in words:
        text = (word.get("text") or "").strip()
        if not text:
            continue
        if out and not word.get("join"):
            out.append(" ")
        out.append(text)
    return "".join(out).strip()
