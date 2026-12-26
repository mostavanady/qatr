"""The standalone transcription engine: audio in, transcript out.

It knows nothing about Telegram. The bot in Phase 4 calls this and nothing else,
so the engine can be tested, benchmarked and swapped on its own.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .terms import DEFAULT_TERMS, TermHit, Vocabulary

MODES = ("verbatim", "organized", "timestamped")

# Openers a lecturer actually uses to move to a new topic. Used only to split
# sections in `organized` mode; the heading is the lecturer's own sentence, so
# nothing is invented.
SECTION_MARKERS = (
    "النهاردة هنتكلم", "النهارده هنتكلم", "هنتكلم النهاردة", "هنبدأ بـ", "نبدأ بـ",
    "تاني حاجة", "الحاجة التانية", "الحاجه التانيه", "تالت حاجة", "الحاجة التالتة",
    "بعد كده", "بعد كدا", "تعالوا نتكلم", "نيجي بقى", "نيجي دلوقتي",
    "آخر حاجة", "اخر حاجة", "الحاجة الأخيرة", "خلاص كده", "نخلص بـ",
)


@dataclass
class Segment:
    start: float
    end: float
    text: str


@dataclass
class Transcript:
    segments: list[Segment]
    text: str
    mode: str
    language: str
    duration: float
    model: str
    elapsed: float
    terms_found: list[str] = field(default_factory=list)
    term_hits: list[TermHit] = field(default_factory=list)

    @property
    def realtime_factor(self) -> float:
        return round(self.elapsed / self.duration, 3) if self.duration else 0.0

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "language": self.language,
            "duration_s": round(self.duration, 1),
            "model": self.model,
            "elapsed_s": round(self.elapsed, 1),
            "realtime_factor": self.realtime_factor,
            "terms_found": self.terms_found,
            "segments": [{"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text} for s in self.segments],
        }


def _ffmpeg_16k_mono(src: Path, dst: Path) -> Path:
    result = subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
         "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(dst)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr.strip()[:300]}")
    return dst


def _clock(seconds: float, comma: bool = False) -> str:
    ms = int(round((seconds - int(seconds)) * 1000))
    total = int(seconds)
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    sep = "," if comma else "."
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


class TranscriptionEngine:
    def __init__(
        self,
        model_size: str = "small",
        compute_type: str = "int8",
        cpu_threads: int | None = None,
        terms_path: Path | str = DEFAULT_TERMS,
        download_root: str | None = None,
    ):
        from faster_whisper import WhisperModel  # imported late: the CLI can still --help without it

        self.model_size = model_size
        self.vocab = Vocabulary.load(terms_path)
        self.model = WhisperModel(
            model_size,
            device="cpu",
            compute_type=compute_type,
            cpu_threads=cpu_threads or 0,
            download_root=download_root,
        )

    def transcribe(
        self,
        audio: Path | str,
        mode: str = "verbatim",
        language: str = "ar",
        beam_size: int = 5,
        progress=None,
    ) -> Transcript:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        audio = Path(audio)
        started = time.time()
        with tempfile.TemporaryDirectory(prefix="lw-") as tmp:
            wav = _ffmpeg_16k_mono(audio, Path(tmp) / "audio.wav")
            segments_iter, info = self.model.transcribe(
                str(wav),
                language=language,
                task="transcribe",
                beam_size=beam_size,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 500},
                initial_prompt=self.vocab.prompt(),
                condition_on_previous_text=True,
            )
            raw: list[Segment] = []
            for item in segments_iter:
                text = (item.text or "").strip()
                if text:
                    raw.append(Segment(start=item.start, end=item.end, text=text))
                    if progress:
                        progress(item.end, info.duration)

        rewritten: list[Segment] = []
        hits: list[TermHit] = []
        for segment in raw:
            text, segment_hits = self.vocab.rewrite(segment.text)
            rewritten.append(Segment(segment.start, segment.end, text))
            hits.extend(segment_hits)

        text = self._render(rewritten, mode)
        found = sorted({h.en for h in hits} | set(self.vocab.detect_english(text)))
        return Transcript(
            segments=rewritten,
            text=text,
            mode=mode,
            language=language,
            duration=float(info.duration),
            model=self.model_size,
            elapsed=time.time() - started,
            terms_found=found,
            term_hits=hits,
        )

    # ---------- output shaping ----------
    def _render(self, segments: list[Segment], mode: str) -> str:
        if mode == "verbatim":
            return " ".join(s.text for s in segments).strip()
        if mode == "timestamped":
            return "\n".join(f"[{_clock(s.start)} --> {_clock(s.end)}] {s.text}" for s in segments)
        return self._organized(segments)

    def _organized(self, segments: list[Segment]) -> str:
        """Paragraphs, plus a section break where the lecturer clearly moves on.

        The heading is the lecturer's own opening sentence, kept verbatim. The
        engine never writes a heading of its own.
        """
        sections: list[list[Segment]] = [[]]
        for segment in segments:
            if sections[-1] and self._is_marker(segment.text):
                sections.append([])
            sections[-1].append(segment)

        blocks: list[str] = []
        for index, section in enumerate(sections):
            if not section:
                continue
            first = section[0].text
            body = section
            if index > 0 and self._is_marker(first):
                blocks.append(f"## {first}")
                body = section[1:]
            paragraph: list[str] = []
            size = 0
            for segment in body:
                paragraph.append(segment.text)
                size += len(segment.text)
                if size > 420:
                    blocks.append(" ".join(paragraph))
                    paragraph, size = [], 0
            if paragraph:
                blocks.append(" ".join(paragraph))
        return "\n\n".join(blocks).strip()

    @staticmethod
    def _is_marker(text: str) -> bool:
        head = text.strip()[:40]
        return any(head.startswith(marker) for marker in SECTION_MARKERS)


def write_srt(transcript: Transcript, path: Path) -> Path:
    lines: list[str] = []
    for index, segment in enumerate(transcript.segments, start=1):
        lines.append(str(index))
        lines.append(f"{_clock(segment.start, True)} --> {_clock(segment.end, True)}")
        lines.append(segment.text)
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_txt(transcript: Transcript, path: Path) -> Path:
    header = (
        f"# تفريغ محاضرة\n"
        f"الموديل: {transcript.model}   |   المدة: {_clock(transcript.duration)}   |   النمط: {transcript.mode}\n"
        f"المصطلحات الإنجليزية اللي اتعرّفت: {', '.join(transcript.terms_found) or 'لا شيء'}\n"
        f"{'-' * 60}\n\n"
    )
    path.write_text(header + transcript.text + "\n", encoding="utf-8")
    return path
