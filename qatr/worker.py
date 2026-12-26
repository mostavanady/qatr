"""The job worker: take one queued recording, turn it into files, send them back.

Runs anywhere with Python and ffmpeg - a GitHub Actions job, a laptop, or a
future server. It never assumes it is the only worker: the store hands out one
job at a time, and a job that is claimed is marked running before any work.
"""
from __future__ import annotations

import logging
import hashlib
import os
import subprocess
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path

import requests

from .audio import AudioError, detect_silences, extract_chunk, has_audio, plan_chunks, probe_duration
from .config import BOT_API_DOWNLOAD_LIMIT_MB, DISPLAY_NAME, NAME_AR, Config
from .engines import QuotaError
from .formats import DocMeta, write_docx, write_pdf, write_srt, write_txt
from .stitch import dedupe_join
from .telegram import Telegram, TelegramError
from . import latinize
from .terms import Vocabulary

log = logging.getLogger("qatr.worker")

MESSAGES = {
    "received": "استلمت التسجيل. هبدأ أفّرغه وأبعتهولك.",
    "too_big": (
        "الملف ده كبير على تليجرام\n"
        "أسهل حل: ارفعه على Google Drive أو Dropbox، خلّيه مفتوح للكل (Anyone with the link)، "
        "وابعتلي اللينك هنا — هجيبه وأفرّغه عادي."
    ),
    "link_not_public": (
        "مش قادر أفتح اللينك\n"
        "اتأكد إن الملف مفتوح للكل (Anyone with the link) وابعتلي اللينك تاني."
    ),
    "folder_link": "اللينك ده فولدر مش ملف. افتحه، دوس على المحاضرة نفسها، وابعتلي لينك الملف.",
    "link_too_big": "الملف اللي في اللينك كبير أوي عليّ دلوقتي",
    "working": "بفرّغ… الجزء {done} من {total}",
    "polishing": "بظبط المصطلحات…",
    "cached": "المحاضرة دي متفرغة قبل كده — دي الملفات.",
    "cached_hint": "لو عايز تفريغ جديد اضغط الزرار اللي تحت.",
    "failed": (
        "حصلت مشكلة وأنا بفرّغ التسجيل، ومقدرتش أكمّله.\n"
        "ابعت الملف تاني وأنا هحاول من جديد — ولو اتكرر قولي وأنا أشوف السبب."
    ),
    "no_audio": "الملف ده مفيهوش صوت.",
    "quota": "في ضغط على البوت دلوقتي، استنى شوية وجرّب تاني",
    "download_failed": "مش عارف أنزّل الملف من تليجرام. ابعته تاني.",
}


def _engine_for(cfg: Config):
    from . import engines

    if cfg.engine == "gemini":
        return engines.GeminiEngine(cfg, cfg.gemini_api_key)
    if cfg.engine == "groq":
        return engines.GroqEngine(cfg, cfg.groq_api_key)
    if cfg.engine == "cloudflare":
        return engines.CloudflareEngine(cfg, "")
    if cfg.engine == "whisper":
        return _WhisperEngine(cfg)
    raise ValueError(f"unknown engine {cfg.engine}")


class _WhisperEngine:
    """Local faster-whisper, for a machine with enough RAM (not a Worker)."""

    name = "whisper"

    def __init__(self, cfg: Config):
        from .local_engine import TranscriptionEngine

        self.engine = TranscriptionEngine(
            model_size=os.environ.get("WHISPER_MODEL", "small"),
            compute_type=os.environ.get("WHISPER_COMPUTE", "int8"),
        )

    def transcribe(self, path: Path, seconds: float, terms: list[str]) -> str:
        return self.engine.transcribe(path, mode="verbatim").text


def _download_link(url: str, dest: Path, max_bytes: int) -> Path:
    """Fetch the bytes behind a share link, trying each known direct form."""
    from .links import USER_AGENT, direct_urls, is_drive_folder

    if is_drive_folder(url):
        raise AudioError(MESSAGES["folder_link"])

    for candidate in direct_urls(url) or [url]:
        try:
            with requests.get(candidate, stream=True, timeout=120, allow_redirects=True,
                              headers={"User-Agent": USER_AGENT}) as response:
                if response.status_code != 200:
                    continue
                ctype = (response.headers.get("content-type") or "").lower()
                if ctype.startswith("text/html"):
                    continue          # a sign-in or "request access" page, not the file
                written = 0
                with dest.open("wb") as handle:
                    for piece in response.iter_content(1 << 20):
                        written += len(piece)
                        if written > max_bytes:
                            raise AudioError(MESSAGES["link_too_big"].format(
                                size=written / (1024 ** 2)))
                        handle.write(piece)
                if written:
                    return dest
        except requests.RequestException:
            continue
    raise AudioError(MESSAGES["link_not_public"])


def _fetch_source(cfg: Config, job: dict, tg: Telegram, dest: Path) -> Path:
    limit = cfg.max_file_mb * 1024 * 1024
    if job.get("source_url"):
        return _download_link(job["source_url"], dest, limit)

    size = int(job.get("file_size") or 0)
    if size > limit:
        raise AudioError(MESSAGES["too_big"].format(size=size / (1024 ** 2)))
    file_path, real_size = tg.get_file(job["file_id"])
    if real_size and real_size > limit:
        raise AudioError(MESSAGES["too_big"].format(size=real_size / (1024 ** 2)))
    return tg.download(file_path, dest)



def fingerprint(path: Path) -> str:
    """SHA-256 of the DECODED audio, so a re-wrapped or re-encoded copy still matches.

    Telegram hands the same recording back in different containers (voice note,
    file, forwarded copy), and hashing the raw bytes misses all of those. Hashing
    mono 16 kHz PCM keys the cache on what the lecture sounds like instead.
    """
    digest = hashlib.sha256()
    try:
        process = subprocess.Popen(
            ["ffmpeg", "-v", "quiet", "-i", str(path), "-ac", "1", "-ar", "16000",
             "-f", "s16le", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        assert process.stdout is not None
        for block in iter(lambda: process.stdout.read(1024 * 256), b""):
            digest.update(block)
        process.wait(timeout=600)
    except Exception:                      # noqa: BLE001 - fall back to the bytes
        log.exception("audio fingerprint failed, hashing the file instead")
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    return digest.hexdigest()


def _deliver(cfg: Config, work: Path, meta, text: str,
             timed: list[tuple[float, float, str]], job: dict, tg: Telegram) -> None:
    """Write the requested formats from the transcript and send them."""
    written: list[tuple[Path, str]] = []
    if "txt" in cfg.output_formats:
        written.append((write_txt(work / "transcript.txt", meta, text), "نص"))
    if "srt" in cfg.output_formats:
        written.append((write_srt(work / "transcript.srt", timed), "ترجمة"))
    if "docx" in cfg.output_formats:
        written.append((write_docx(work / "transcript.docx", meta, text), "Word"))
    if "pdf" in cfg.output_formats:
        sections = [(None if i == 0 else start, piece)
                    for i, (start, _end, piece) in enumerate(timed)]
        written.append((write_pdf(work / "transcript.pdf", meta, sections), "PDF"))
    for path, caption in written:
        # the file arrives named after the lecture, not "transcript"
        tg.send_document(job["chat_id"], path, filename=f"{meta.title}{path.suffix}", caption=caption)


def process_job(cfg: Config, store, job: dict, tg: Telegram | None = None,
                engine=None) -> str:
    """Run one claimed job. Returns the final status."""
    tg = tg or Telegram(cfg.bot_token)
    chat_id = job["chat_id"]
    Path(cfg.work_dir).mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"qatr-{job['id'][:8]}-", dir=str(cfg.work_dir)))
    status_message = job.get("message_id")

    def say(text: str) -> None:
        # A bot cannot edit the user's own message, so every status is a fresh
        # message. A failed send must never take the job down with it.
        try:
            tg.send_message(chat_id, text)
        except Exception:                # noqa: BLE001
            log.debug("status message skipped", exc_info=True)

    try:
        source = work / f"source{Path(job.get('file_name') or 'audio.m4a').suffix or '.m4a'}"
        try:
            _fetch_source(cfg, job, tg, source)
        except AudioError as exc:
            store.set_status(job["id"], "failed", error=str(exc))
            say(str(exc))
            return "failed"

        if not has_audio(source):
            store.set_status(job["id"], "failed", error="no audio stream")
            say(MESSAGES["no_audio"])
            return "failed"

        duration = probe_duration(source)
        cache_key = f"lecture:{fingerprint(source)}"
        cached = None if job.get("force") else store._get(cache_key)
        log.info("cache %s for %s (force=%s)", "HIT" if cached else "miss",
                 cache_key[:24], bool(job.get("force")))
        if cached and cached.get("text"):
            text = cached["text"]
            title = Path(job.get("file_name") or "محاضرة").stem or "محاضرة"
            meta = DocMeta.now(title, cached.get("seconds") or duration, mode="verbatim",
                               model="cache")
            meta.terms = tuple(Vocabulary.load(cfg.terms_file).detect_english(text))
            say(MESSAGES["cached"])
            tg.send_message(chat_id, MESSAGES["cached_hint"],
                            reply_markup={"inline_keyboard": [[
                                {"text": "فرّغها من جديد",
                                 "callback_data": f"re:{cache_key.split(':', 1)[1]}"}]]})
            _deliver(cfg, work, meta, text, [(0.0, duration, text)], job, tg)
            store.set_status(job["id"], "done", duration=duration)
            return "done"

        silences = detect_silences(source)
        quiet = sum(max(0.0, end - start) for start, end in silences)
        speech = max(duration - quiet, 1.0)
        log.info("audio: %.1f min, silence %.1f min (%.0f%%), speech %.1f min",
                 duration / 60, quiet / 60, 100 * quiet / max(duration, 1), speech / 60)
        pieces = plan_chunks(duration, cfg.chunk_seconds, silences)
        engine = engine or _engine_for(cfg)
        vocab = Vocabulary.load(cfg.terms_file)
        terms = vocab.english

        texts: list[str] = []
        timed: list[tuple[float, float, str]] = []

        def transcribe_piece(start: float, length: float, tag: str,
                             depth: int = 0, retried: bool = False) -> str:
            """Transcribe one piece; if it comes back suspiciously thin, split it
            in two and try again. A lecture never speaks slower than ~70 words a
            minute, so anything far under that lost speech somewhere."""
            chunk = work / f"chunk_{tag}.mp3"
            # a small overlap into the silence the cut sits in: no word is lost
            # at a boundary, and silence means nothing is said twice
            pad = 1.5
            begin = max(0.0, start - pad)
            end = min(duration, start + length + pad)
            extract_chunk(source, begin, end - begin, chunk)
            try:
                raw = engine.transcribe(chunk, end - begin, terms)
            finally:
                chunk.unlink(missing_ok=True)
            minutes = max((end - begin) / 60, 0.1)
            quiet_here = sum(max(0.0, min(e, end) - max(s0, begin))
                             for s0, e in silences if e > begin and s0 < end)
            speech_minutes = max(minutes - quiet_here / 60, 0.5)
            words = len(raw.split())
            wpm = words / speech_minutes
            log.info("piece %s: %.1f min (%.1f speaking), %s words, %.0f words per speaking minute",
                     tag, minutes, speech_minutes, words, wpm)
            if wpm < 60 and not retried:
                # the model sometimes returns almost nothing for a slice it can
                # read fine a moment later: ask again before restructuring
                log.info("piece %s came back thin (%.0f wpm) - asking again", tag, wpm)
                return transcribe_piece(start, length, tag, depth, retried=True)
            if wpm < 60 and (end - begin) > 240 and depth < 2:
                log.info("piece %s still thin (%.0f wpm) - splitting it in half", tag, wpm)
                half = (end - begin) / 2
                left = transcribe_piece(begin, half, f"{tag}a", depth + 1)
                right = transcribe_piece(begin + half, end - begin - half, f"{tag}b", depth + 1)
                return f"{left} {right}"
            if wpm < 60:
                # still nothing from this slice: a second engine gets one try
                from . import engines as _engines

                spare = work / f"chunk_{tag}_cf.mp3"
                extract_chunk(source, begin, end - begin, spare)
                try:
                    second = _engines.transcribe_with_model(cfg, spare, end - begin)
                finally:
                    spare.unlink(missing_ok=True)
                if len(second.split()) > len(raw.split()):
                    log.info("piece %s: the lite model gave %s words instead of %s",
                             tag, len(second.split()), len(raw.split()))
                    raw = second
                    wpm = len(raw.split()) / speech_minutes
                extract_chunk(source, begin, end - begin, spare)
                try:
                    alt = _engines.transcribe_with_cf(cfg, spare, end - begin)
                finally:
                    spare.unlink(missing_ok=True)
                if len(alt.split()) > len(raw.split()):
                    log.info("piece %s: whisper gave %s words instead of %s",
                             tag, len(alt.split()), len(raw.split()))
                    raw = alt
                else:
                    log.warning("piece %s: no engine could read %.1f min from %s",
                                tag, minutes, begin)
            return raw

        for index, (start, length) in enumerate(pieces, start=1):
            say(MESSAGES["working"].format(done=index, total=len(pieces)))
            raw = transcribe_piece(start, length, f"{index:02d}")
            texts.append(raw)
            timed.append((start, start + length, raw))

        text = dedupe_join(texts)
        if text.strip():
            # the term repair reads the WHOLE lecture: glossary first, then the
            # fix, then a verification pass
            say(MESSAGES["polishing"])
            try:
                text, fixes, stats = latinize.repair_lecture(text, cfg, known=terms)
            except Exception:          # noqa: BLE001 - never lose a finished transcript
                # the repair is an improvement, not a requirement: a quota wall or
                # a bug here still delivers the stage-one transcript
                log.exception("term repair failed - sending the transcript uncorrected")
                stats = {"failed": True}
            log.info("coverage: %s words over %.1f speaking minutes = %.0f words per speaking minute",
                     len(text.split()), speech / 60, len(text.split()) / (speech / 60))
            log.info("repair: glossary %s, fixes %s, words %s -> %s, drift %.2f%%, left %s, "
                     "calls gemini %s / cf %s",
                     stats.get("glossary"), stats.get("fixes"), stats.get("words_before"),
                     stats.get("words_after"), 100 * stats.get("drift", 0), stats.get("left"),
                     stats.get("calls_gemini"), stats.get("calls_cf"))
            # keep the per-part timings but show the repaired text in the PDF and SRT:
            # split the repaired lecture back along the original part lengths
            sizes = [max(len(piece), 1) for piece in texts]
            total = sum(sizes)
            cursor, repaired_parts = 0, []
            for i, size in enumerate(sizes):
                take = len(text) if i == len(sizes) - 1 else int(len(text) * size / total)
                repaired_parts.append(text[cursor:cursor + take].strip())
                cursor += take
            texts = repaired_parts
            timed = [(start, end, piece) for (start, end, _old), piece in zip(timed, texts)]
        if not text.strip():
            store.set_status(job["id"], "failed", error="empty transcript")
            say(MESSAGES["failed"].format(error="مفيش كلام اتفهم في التسجيل"))
            return "failed"

        export_key = os.environ.get("QATR_EXPORT_KEY", "").strip()
        if export_key:
            try:                       # hand the raw transcript back for review
                from .kvstore import KVStore

                KVStore(cfg.cf_account_id, cfg.kv_namespace_id, cfg.cf_api_token)._put(
                    export_key, {"text": text, "seconds": duration})
                log.info("exported transcript to %s", export_key)
            except Exception:          # noqa: BLE001 - an export must never fail the job
                log.exception("export failed")

        title = Path(job.get("file_name") or "محاضرة").stem or "محاضرة"
        meta = DocMeta.now(title, duration, mode="verbatim", model=getattr(engine, "name", cfg.engine))
        meta.terms = tuple(vocab.detect_english(text))

        _deliver(cfg, work, meta, text, timed, job, tg)

        try:                           # one write per lecture, and no user data
            store._put(cache_key, {"text": text, "seconds": duration,
                                   "file_id": job.get("file_id"),
                                   "file_name": job.get("file_name"),
                                   "file_size": job.get("file_size")})
        except Exception:              # noqa: BLE001 - the cache must never fail a job
            log.exception("cache write failed")
        store.set_status(job["id"], "done", duration=duration)
        return "done"

    except QuotaError:
        store.set_status(job["id"], "failed", error="quota")
        say(MESSAGES["quota"])
        return "failed"
    except (TelegramError, AudioError) as exc:
        store.set_status(job["id"], "failed", error=str(exc)[:300])
        say(MESSAGES["failed"].format(error=exc))
        return "failed"
    except Exception as exc:  # noqa: BLE001 - the job must never vanish silently
        log.exception("job %s failed", job["id"])
        store.set_status(job["id"], "failed", error=repr(exc)[:300])
        say(MESSAGES["failed"].format(error=type(exc).__name__))
        return "failed"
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
            if once:
                break
            if time.time() - started > max_seconds:
                break
            time.sleep(idle_sleep)
            continue
        if engine is None:
            engine = _engine_for(cfg)
        process_job(cfg, store, job, tg=tg, engine=engine)
        processed += 1
        if once and processed >= 10:
            break
        if time.time() - started > max_seconds:
            break
    return processed
