"""One recording in, one PDF and one TXT out.

The whole pipeline lives in `process_job`:

    fetch the file -> cut it into 9-minute pieces -> transcribe each piece
    -> check every piece carries speech -> join them
    -> check the whole transcript against the running time
    -> write the PDF and the TXT -> send them

Nothing is cached and no format is chosen. A recording that came back
incomplete is never delivered as if it were whole.
"""
from __future__ import annotations

import logging
import re
import shutil
import tempfile
import time
from datetime import date
from pathlib import Path

from .audio import AudioError, detect_silences, extract_chunk, has_audio, plan_chunks, probe_duration
from .config import Config
from .engines import QuotaError
from .formats import DocMeta, write_pdf, write_txt
from .stitch import dedupe_join
from .telegram import Telegram, TelegramError
from . import engines

log = logging.getLogger("qatr.worker")

MESSAGES = {
    "not_audio": "ده مش ملف صوت. ابعته mp3 أو m4a أو ogg أو wav، أو فيديو فيه صوت.",
    "unclear": "الصوت مش مفهوم. ابعت التسجيل تاني بصوت أوضح.",
    "quota": "في ضغط على البوت دلوقتي، استنى شوية وجرّب تاني",
    "gap": ("الجزء من الدقيقة {where} في التسجيل مش اتفهم.\n"
            "ابعت التسجيل تاني، أو ابعت الجزء ده لوحده وأنا أكمله."),
}

WORDS_PER_MINUTE = 60          # a lecture never speaks slower than this
MOST_WORDS_PER_MINUTE = 220    # ... and never faster: above this the answer ran away
WHOLE_MIN, WHOLE_MAX = 40, 260  # the whole transcript against the running time


def latin_share(text: str) -> float:
    """The share of the words that came out in Latin letters."""
    words = text.split()
    latin = re.findall(r"[A-Za-z][A-Za-z'\-]{1,}", text)
    return 100 * len(latin) / max(len(words), 1)


def _engine_for(cfg: Config):
    """The transcription engine this deployment uses."""
    if cfg.engine == "groq":
        return engines.GroqEngine(cfg, cfg.groq_api_key)
    return engines.GeminiEngine(cfg, cfg.gemini_api_key)


def _fetch_source(cfg: Config, job: dict, tg: Telegram, dest: Path) -> Path:
    """Download the recording Telegram is holding for this job."""
    file_path, _size = tg.get_file(job["file_id"])
    return tg.download(file_path, dest)


def _rate(text: str, seconds: float) -> float:
    return len(text.split()) / max(seconds / 60, 0.1)


def _believable(text: str, seconds: float) -> bool:
    """A real lecture sits between the two bounds; outside them the answer is broken."""
    return WORDS_PER_MINUTE <= _rate(text, seconds) <= MOST_WORDS_PER_MINUTE


def _read_piece(cfg: Config, engine, chunk: Path, seconds: float, tag: str) -> str:
    """Transcribe one piece; a thin or runaway answer is asked again, then given to a second engine."""
    raw = engine.transcribe(chunk, seconds, [])
    if _believable(raw, seconds):
        return raw

    log.info("piece %s came back at %.0f words per minute (%d words in %.1f min) - asking again",
             tag, _rate(raw, seconds), len(raw.split()), seconds / 60)
    second_try = engine.transcribe(chunk, seconds, [])
    if _believable(second_try, seconds):
        return second_try
    if abs(_rate(second_try, seconds) - 110) < abs(_rate(raw, seconds) - 110):
        raw = second_try

    log.info("piece %s still off - trying the second engine", tag)
    try:
        other = engines.transcribe_with_model(cfg, chunk, seconds)
    except Exception:                    # noqa: BLE001 - the second engine is a bonus
        log.exception("second engine failed on piece %s", tag)
        return raw
    if _believable(other, seconds) and len(other.split()) > len(raw.split()):
        return other
    return raw


def _transcribe(cfg: Config, engine, source: Path, work: Path,
                pieces: list[tuple[float, float]]) -> tuple[str, list[tuple[float, float]]]:
    """Transcribe every piece in order; return the text and any piece that stayed empty."""
    texts: list[str] = []
    gaps: list[tuple[float, float]] = []
    for index, (start, length) in enumerate(pieces, start=1):
        chunk = work / f"piece_{index:02d}.mp3"
        extract_chunk(source, start, length, chunk)
        try:
            raw = _read_piece(cfg, engine, chunk, length, f"{index:02d}")
        finally:
            chunk.unlink(missing_ok=True)
        log.info("piece %d/%d: %.1f min, %s words (%.0f per minute)",
                 index, len(pieces), length / 60, len(raw.split()), _rate(raw, length))
        if not _believable(raw, length):
            gaps.append((start, start + length))
        texts.append(raw)
    return dedupe_join(texts), gaps


def _where(gaps: list[tuple[float, float]]) -> str:
    """The minute ranges that came back empty, in the words a person uses."""
    parts = [f"{int(start // 60)}:{int(start % 60):02d}" for start, _end in gaps]
    return " و ".join(parts)


def _deliver(work: Path, meta: DocMeta, text: str, job: dict, tg: Telegram) -> None:
    """Write the PDF and the TXT, then send both named after the lecture."""
    pdf = write_pdf(work / "lecture.pdf", meta, [(None, text)])
    txt = write_txt(work / "lecture.txt", meta, text)
    tg.send_document(job["chat_id"], pdf, filename=f"{meta.title}.pdf", caption="PDF")
    tg.send_document(job["chat_id"], txt, filename=f"{meta.title}.txt", caption="TXT")


def process_job(cfg: Config, store, job: dict, tg: Telegram | None = None,
                engine=None) -> str:
    """Run one job from the recording to the two files."""
    tg = tg or Telegram(cfg.bot_token)
    chat_id = job["chat_id"]
    Path(cfg.work_dir).mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"qatr-{job['id'][:8]}-", dir=str(cfg.work_dir)))

    def say(text: str) -> None:
        try:
            tg.send_message(chat_id, text)
        except Exception:                # noqa: BLE001 - a status must never fail a job
            log.debug("message skipped", exc_info=True)

    def stop(reason: str, message: str) -> str:
        store.set_status(job["id"], "failed", error=reason)
        say(message)
        return "failed"

    try:
        source = work / "source.m4a"
        try:
            _fetch_source(cfg, job, tg, source)
        except AudioError:
            return stop("download", MESSAGES["not_audio"])

        if not has_audio(source):
            return stop("no audio stream", MESSAGES["not_audio"])

        duration = probe_duration(source)
        pieces = plan_chunks(duration, cfg.chunk_seconds, detect_silences(source), search=60)
        engine = engine or _engine_for(cfg)
        text, gaps = _transcribe(cfg, engine, source, work, pieces)

        if gaps:
            return stop(f"gaps {gaps}", MESSAGES["gap"].format(where=_where(gaps)))
        if not text.strip():
            return stop("empty transcript", MESSAGES["unclear"])

        per_minute = len(text.split()) / max(duration / 60, 0.1)
        if not WHOLE_MIN <= per_minute <= WHOLE_MAX:
            return stop(f"{per_minute:.0f} words per minute", MESSAGES["unclear"])

        log.info("transcript: %s words, %.0f per minute, Latin %.1f%%",
                 len(text.split()), per_minute, latin_share(text))

        title = Path(job.get("file_name") or "").stem
        if not title or title.lower() in ("voice", "lecture", "audio", "video", "file"):
            title = f"محاضرة {date.today().isoformat()}"
        meta = DocMeta.now(title, duration, mode="verbatim",
                           model=getattr(engine, "name", cfg.engine))
        _deliver(work, meta, text, job, tg)
        store.set_status(job["id"], "done", duration=duration)
        return "done"

    except QuotaError:
        return stop("quota", MESSAGES["quota"])
    except (TelegramError, AudioError) as exc:
        return stop(str(exc)[:300], MESSAGES["unclear"])
    except Exception as exc:             # noqa: BLE001 - a job must never vanish silently
        log.exception("job %s failed", job["id"])
        return stop(repr(exc)[:300], MESSAGES["unclear"])
    finally:
        if not cfg.keep_audio:
            shutil.rmtree(work, ignore_errors=True)


def run(cfg: Config, store, once: bool = False, max_seconds: int = 330 * 60,
        idle_sleep: int = 10) -> int:
    """Process queued jobs. `once` drains what is pending and exits."""
    started = time.time()
    processed = 0
    tg = Telegram(cfg.bot_token)
    engine = None
    while True:
        job = store.claim_next()
        if job is None:
            if once or time.time() - started > max_seconds:
                break
            time.sleep(idle_sleep)
            continue
        if engine is None:
            engine = _engine_for(cfg)
        process_job(cfg, store, job, tg=tg, engine=engine)
        processed += 1
        if (once and processed >= 10) or time.time() - started > max_seconds:
            break
    return processed
