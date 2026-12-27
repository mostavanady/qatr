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
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from .audio import (AudioError, detect_silences, extract_chunk, has_audio, is_quiet,
                    plan_chunks, probe_duration)
from .config import BOT_API_DOWNLOAD_LIMIT_MB, NAME_AR, Config
from .engines import QuotaError
from .formats import DocMeta, _clock, write_pdf, write_txt
from .stitch import dedupe_join
from .telegram import Telegram, TelegramError
from . import engines, termfix, termsfix
from .terms import Vocabulary

log = logging.getLogger("qatr.worker")

MESSAGES = {
    "not_audio": "ده مش ملف صوت. ابعته mp3 أو m4a أو ogg أو wav، أو فيديو فيه صوت.",
    "unclear": "الصوت مش مفهوم. ابعت التسجيل تاني بصوت أوضح.",
    "quota": ("في ضغط على طلبات التفريغ دلوقتي — جرّب تاني بعد ٥ دقايق 🙏"),
    "quota_day": ("خلصت حصة التفريغ بتاعتي النهاردة. هرجع أشتغل تاني الساعة ١٠ الصبح "
                  "بتوقيت القاهرة — ابعت التسجيل بعد كده وأنا هوصلك النص 🙏"),
    "gap": ("الجزء من الدقيقة {where} في التسجيل مش اتفهم.\n"
            "ابعت التسجيل تاني، أو ابعت الجزء ده لوحده وأنا أكمله."),
    "download": ("مش عارف أنزّل الملف من تليجرام دلوقتي — ده بيحصل لو الملف كبير "
                 "أو السيرفر مشغول.\nابعت الملف تاني بعد دقيقة 🙏"),
    "temporary": ("حصلت مشكلة مؤقتة عندي وأنا بفرّغ التسجيل.\n"
                  "ابعت التسجيل تاني بعد شوية 🙏"),
}

FLOOR = 40                 # below this a piece carries no usable speech
TARGET_MIN, TARGET_MAX = 100, 150   # a lecture's natural speaking rate
CEILING = 220              # above this the answer ran away
ATTEMPTS = 2               # tries per piece before it is split
PIECES_IN_FLIGHT = 2       # pieces read at the same time, inside the token budget
SPLIT_AT = 200             # seconds; a piece longer than this can be cut in half


def _engine_for(cfg: Config):
    """The transcription engine this deployment uses."""
    if cfg.engine == "groq":
        return engines.GroqEngine(cfg, cfg.groq_api_key)
    if cfg.engine == "tinyasr":
        from .tinyasr_engine import TinyASREngine

        return TinyASREngine(cfg)
    return engines.GeminiEngine(cfg, cfg.gemini_api_key)


def _fetch_source(cfg: Config, job: dict, tg: Telegram, dest: Path) -> Path:
    """Download the recording Telegram is holding for this job.

    A job carries a Telegram file_id. A job with a direct link instead (a Drive
    file, or a test fixture) is fetched over HTTP: the same bytes, so everything
    downstream is unchanged.
    """
    if not job.get("file_id"):
        url = (job.get("source_url") or "").strip()
        if not url:
            raise AudioError("the job has neither a file nor a link")
        import requests

        from .links import USER_AGENT, direct_urls

        limit = max(cfg.max_file_mb, BOT_API_DOWNLOAD_LIMIT_MB) * 1024 * 1024
        for candidate in direct_urls(url) or [url]:
            with requests.get(candidate, stream=True, timeout=120, allow_redirects=True,
                              headers={"User-Agent": USER_AGENT}) as response:
                if response.status_code != 200:
                    continue
                if (response.headers.get("content-type") or "").lower().startswith("text/html"):
                    continue
                written = 0
                with dest.open("wb") as handle:
                    for piece in response.iter_content(1 << 20):
                        written += len(piece)
                        if written > limit:
                            raise AudioError(f"the file is larger than {limit // (1024 * 1024)} MB")
                        handle.write(piece)
                if written:
                    log.info("downloaded %s from a link: %.1f MB", url[:60], written / 1e6)
                    return dest
        raise AudioError("could not download the link")
    file_path, _size = tg.get_file(job["file_id"])
    return tg.download(file_path, dest)


def _rate(text: str, seconds: float) -> float:
    """Words per minute of speech."""
    return len(text.split()) / max(seconds / 60, 0.1)


def _distance(rate: float) -> float:
    """How far a rate sits from the natural band; 0 inside it."""
    if TARGET_MIN <= rate <= TARGET_MAX:
        return 0.0
    return min(abs(rate - TARGET_MIN), abs(rate - TARGET_MAX))


def _best(texts: list[str], seconds: float) -> str:
    """The attempt closest to the natural band, preferring the fullest answer."""
    if not texts:
        return ""
    return min(texts, key=lambda t: (_distance(_rate(t, seconds)), -len(t.split())))


def _quota_like(exc: Exception) -> bool:
    """A rate limit is a pause, not a lost piece."""
    text = str(exc).lower()
    return any(word in text for word in ("429", "resource_exhausted", "quota", "rate limit",
                                         "too many requests"))


def _attempt(engine, chunk: Path, seconds: float) -> str:
    """One transcription attempt; a busy service is waited out, a failure is an empty answer."""
    for wait in (0, 20, 45):
        if wait:
            log.info("service busy - waiting %ds before asking again", wait)
            time.sleep(wait)
        try:
            return engine.transcribe(chunk, seconds, [])
        except Exception as exc:         # noqa: BLE001 - one failed try is not a lost piece
            if not _quota_like(exc):
                log.exception("an attempt failed on %s", chunk.name)
                return ""
            log.warning("rate limited on %s: %s", chunk.name, str(exc)[:140])
    return ""


def _read_span(cfg: Config, engine, source: Path, start: float, length: float,
               work: Path, tag: str, depth: int = 0) -> str:
    """Transcribe a span with several parallel tries, splitting it when every try is off."""
    chunk = work / f"span_{tag}.mp3"
    extract_chunk(source, start, length, chunk)
    try:
        attempts = 1 if getattr(engine, "local", False) else ATTEMPTS
        with ThreadPoolExecutor(max_workers=attempts) as pool:
            texts = list(pool.map(lambda _i: _attempt(engine, chunk, length), range(attempts)))
        answer = _best(texts, length)
        rate = _rate(answer, length)
        log.info("span %s: %.1f min, best %s words (%.0f per minute) out of %s tries",
                 tag, length / 60, len(answer.split()), rate,
                 [round(_rate(t, length)) for t in texts])
        if rate >= FLOOR:
            return answer
        if is_quiet(chunk):
            log.info("span %s holds no sound - skipped, not a gap", tag)
            return ""
        if depth >= 2 or length <= SPLIT_AT:
            log.warning("span %s stays unusable after %d tries and %d splits", tag, ATTEMPTS, depth)
            return answer
        parts = 2 if depth == 0 else 3          # 4.5 minutes, then 3
        size = length / parts
        log.info("span %s: splitting into %d and reading each on its own", tag, parts)
        pieces = [_read_span(cfg, engine, chunk, index * size,
                             size if index < parts - 1 else length - index * size,
                             work, f"{tag}{'abcdef'[index]}", depth + 1)
                  for index in range(parts)]
        return " ".join(pieces)
    finally:
        chunk.unlink(missing_ok=True)


def _span_is_quiet(source: Path, start: float, length: float, work: Path, index: int) -> bool:
    """Whether a piece that came back empty is simply silent."""
    probe = work / f"quiet_{index:02d}.mp3"
    extract_chunk(source, start, length, probe)
    try:
        return is_quiet(probe)
    finally:
        probe.unlink(missing_ok=True)


def _transcribe(cfg: Config, engine, source: Path, work: Path,
                pieces: list[tuple[float, float]]) -> tuple[list[tuple[float, float, str]],
                                                             list[tuple[float, float]]]:
    """Transcribe the pieces two at a time; the text comes back in lecture order.

    Two pieces in flight is the most the free tier allows: a five-minute piece is
    7,500 audio tokens, two tries of two pieces is 30,000 a minute, under the
    50,000 tokens per minute the free tier gives.
    """
    def one(item: tuple[int, tuple[float, float]]) -> tuple[int, str]:
        index, (start, length) = item
        return index, _read_span(cfg, engine, source, start, length, work, f"{index:02d}")

    ordered = list(enumerate(pieces, start=1))
    with ThreadPoolExecutor(max_workers=PIECES_IN_FLIGHT) as pool:
        results = dict(pool.map(one, ordered))

    parts: list[tuple[float, float, str]] = []
    gaps: list[tuple[float, float]] = []
    for index, (start, length) in ordered:
        raw = results.get(index, "")
        if _rate(raw, length) < FLOOR:
            if _span_is_quiet(source, start, length, work, index):
                log.info("piece %d holds no sound - skipped, not a gap", index)
                continue
            gaps.append((start, start + length))
        parts.append((start, length, raw))
    return parts, gaps


def _trim_overlap(previous: str, text: str) -> str:
    """Drop the words a piece repeats from the end of the one before it."""
    if not previous:
        return text
    tail = previous.split()[-16:]
    words = text.split()
    norm = lambda word: word.strip("،.,!?؟")          # noqa: E731 - a tiny local helper
    for size in range(min(16, len(tail), len(words)), 3, -1):
        if [norm(w) for w in tail[-size:]] == [norm(w) for w in words[:size]]:
            return " ".join(words[size:])
    return text


def _with_timecodes(parts: list[tuple[float, float, str]], every: float = 25.0) -> str:
    """The transcript with a [mm:ss] mark about every 25 seconds, like a study transcript.

    The model returns text per piece, not per second, so each sentence gets the time
    its share of the piece's characters points to: close enough to find the place.
    """
    out: list[str] = []
    previous = ""
    for start, length, text in parts:
        text = _trim_overlap(previous, text.strip())
        previous = text
        sentences = [x for x in re.split(r"(?<=[.!?؟])\s+", text) if x.strip()]
        if not sentences:
            continue
        total = sum(len(x) for x in sentences) or 1
        clock = start
        mark = -every
        for sentence in sentences:
            if clock - mark >= every:
                out.append(f"[{_clock(clock)}]")
                mark = clock
            out.append(sentence.strip())
            clock += length * len(sentence) / total
    return " ".join(out)


def _where(gaps: list[tuple[float, float]]) -> str:
    """The minute ranges that came back empty, in the words a person uses."""
    parts = [f"{int(start // 60)}:{int(start % 60):02d}" for start, _end in gaps]
    return " و ".join(parts)


def _deliver(work: Path, meta: DocMeta, text: str, job: dict, tg: Telegram,
             cfg: Config | None = None, parts: list | None = None) -> None:
    """Write the designed PDF and the TXT, then send both named after the lecture."""
    from .layout import build_pdf

    meta.bot_name = NAME_AR
    timed = list(parts or []) or [(0.0, meta.duration_s, text)]
    vocab = Vocabulary.load(cfg.terms_file) if cfg is not None else None
    pdf = build_pdf(work / "lecture.pdf", meta, timed, cfg=cfg, vocab=vocab)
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
        started = time.time()
        try:
            _fetch_source(cfg, job, tg, source)
        except AudioError:
            return stop("download", MESSAGES["not_audio"])
        log.info("timing: download %.0fs for %.1f MB", time.time() - started,
                 source.stat().st_size / 1e6)

        if not has_audio(source):
            return stop("no audio stream", MESSAGES["not_audio"])

        duration = probe_duration(source)
        pieces = plan_chunks(duration, cfg.chunk_seconds, detect_silences(source), search=45)
        engine = engine or _engine_for(cfg)
        started = time.time()
        parts, gaps = _transcribe(cfg, engine, source, work, pieces)
        text = _with_timecodes(parts)
        log.info("timing: transcription %.0fs for %d pieces", time.time() - started, len(pieces))

        if gaps:
            # deliver what was read, and say plainly which part is missing
            say(MESSAGES["gap"].format(where=_where(gaps)))
            log.warning("delivering a partial transcript, gaps: %s", gaps)
        if not text.strip():
            return stop("empty transcript", MESSAGES["unclear"])

        words = len([w for w in text.split() if not w.startswith("[")])
        per_minute = words / max(duration / 60, 0.1)
        if not FLOOR <= per_minute <= CEILING:
            return stop(f"{per_minute:.0f} words per minute", MESSAGES["unclear"])

        log.info("transcript: %s words, %.0f per minute", words, per_minute)
        if getattr(engine, "local", False):
            # A local model cannot be told to keep English terms, so the terms
            # are put back afterwards: the offline lexicon first (free, no
            # network), then one GitHub Models request that proposes the
            # remaining Arabic-script English words as {ar, en} pairs. If that
            # call fails or has no allowance left, the lexicon result stands and
            # the lecture still ships.
            text, hits = termfix.restore_english_terms(text, Vocabulary.load(cfg.terms_file))
            log.info("term pass: lexicon, %d terms restored", len(hits))
            try:
                before = termfix.latin_share(text)
                text, pairs, stats = termsfix.fix_terms(text, cfg)
                log.info("term pass: model %s pairs, Latin %.1f%% -> %.1f%%",
                         len(pairs or []), before, termfix.latin_share(text))
            except Exception:            # noqa: BLE001 - the lexicon pass already ran
                log.warning("term pass: the model call failed, keeping the lexicon pass",
                            exc_info=True)
        else:
            text, _pairs, terms_stats = termsfix.fix_terms(text, cfg)
            log.info("term pass: %s, Latin %.1f%% -> %.1f%%",
                     terms_stats.get("terms"), terms_stats.get("latin_before"),
                     terms_stats.get("latin_after"))

        # One keyless model call: Arabic title, Arabic outline, and the English
        # words the recognizer wrote in Arabic letters. It costs a few seconds
        # and nothing else; when it fails the rules outline and the lexicon
        # still produce the same document.
        outline = None
        vocab = Vocabulary.load(cfg.terms_file)
        try:
            from . import llm_fmt

            # the model needs the times: each paragraph goes in with its [mm:ss]
            outline = llm_fmt.format_transcript(_with_timecodes(parts))
            pairs = [(ar, en) for ar, en in (outline.get("terms") or {}).items()]
            if pairs:
                curated = set(vocab.variant_map) if vocab is not None else set()
                text, applied = termsfix.apply(text, pairs, curated)
                log.info("model term map: %d pairs, %d applied, Latin %.1f%%",
                         len(pairs), len(applied), termfix.latin_share(text))
        except Exception:                # noqa: BLE001 - the local path must still run
            log.warning("the model call failed, keeping the local outline and terms",
                        exc_info=True)
            outline = None

        title = Path(job.get("file_name") or "").stem
        if not title or title.lower() in ("voice", "lecture", "audio", "video", "file"):
            title = f"محاضرة {date.today().isoformat()}"
        meta = DocMeta.now(title, duration, mode="verbatim",
                           model=getattr(engine, "name", cfg.engine), words=words,
                           outline=outline)
        started = time.time()
        _deliver(work, meta, text, job, tg, cfg=cfg, parts=parts)
        log.info("timing: files %.0fs", time.time() - started)
        store.set_status(job["id"], "done", duration=duration)
        return "done"

    except QuotaError as exc:
        daily = any(word in str(exc).lower()
                    for word in ("per day", "perday", "daily", "rpd", "quota exceeded"))
        return stop(f"quota: {str(exc)[:200]}",
                    MESSAGES["quota_day"] if daily else MESSAGES["quota"])
    except TelegramError as exc:
        return stop(f"download: {str(exc)[:300]}", MESSAGES["download"])
    except AudioError as exc:
        return stop(f"audio: {str(exc)[:300]}", MESSAGES["not_audio"])
    except Exception as exc:             # noqa: BLE001 - a job must never vanish silently
        log.exception("job %s failed", job["id"])
        return stop(repr(exc)[:300], MESSAGES["temporary"])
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
