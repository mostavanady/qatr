"""قَطْر | Train - command line.

  python -m qatr.cli worker --once          process what is queued, then exit
  python -m qatr.cli worker --loop          stay alive and keep draining
  python -m qatr.cli transcribe FILE        run the pipeline on a local file
  python -m qatr.cli webhook set             point Telegram at the Cloudflare Worker
  python -m qatr.cli webhook delete
  python -m qatr.cli status                  queue counts
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .config import DISPLAY_NAME, Config, ConfigError
from .store import make_store


def _cfg() -> Config:
    return Config.from_env()


VALID_FORMATS = ("pdf", "docx", "txt", "srt")


def formats_for(job: dict) -> tuple[str, ...] | None:
    """The single format he picked with the buttons, or None to keep the default."""
    chosen = (job.get("fmt") or "").strip().lower()
    return (chosen,) if chosen in VALID_FORMATS else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qatr", description=f"{DISPLAY_NAME} - Arabic lecture transcription")
    sub = parser.add_subparsers(dest="command", required=True)

    worker = sub.add_parser("worker", help="process queued jobs")
    worker.add_argument("--once", action="store_true", help="drain the queue and exit (for cron)")
    worker.add_argument("--loop", action="store_true", help="keep running")
    worker.add_argument("--max-seconds", type=int, default=330 * 60)

    local = sub.add_parser("transcribe", help="transcribe a local file")
    local.add_argument("file")
    local.add_argument("--out", default=None)
    local.add_argument("--engine", default=None, choices=["gemini", "groq", "cloudflare", "whisper", "tinyasr"])
    local.add_argument("--formats", default=None, help="txt,srt,docx,pdf")

    hook = sub.add_parser("webhook", help="set or delete the Telegram webhook")
    hook.add_argument("action", choices=["set", "delete"])
    hook.add_argument("--url", default=None)

    poll = sub.add_parser("poll", help="one polling run (the GitHub Actions shape)")
    poll.add_argument("--state", default="state/queue.json")
    poll.add_argument("--max-jobs", type=int, default=1)

    job = sub.add_parser("job", help="process one job handed over by the webhook")
    job.add_argument("--payload-file", required=True)

    drain = sub.add_parser("drain", help="process queued jobs from Cloudflare KV")
    drain.add_argument("--max-jobs", type=int, default=1)

    sub.add_parser("status", help="queue counts")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    try:
        cfg = _cfg()
    except ConfigError as exc:
        print(f"إعدادات ناقصة: {exc}", file=sys.stderr)
        return 2

    if args.command == "worker":
        from .worker import run

        store = make_store(cfg)
        processed = run(cfg, store, once=args.once or not args.loop, max_seconds=args.max_seconds)
        print(json.dumps({"processed": processed, "counts": store.counts()}, ensure_ascii=False))
        return 0

    if args.command == "poll":
        from .poll import poll_once

        result = poll_once(cfg, args.state, max_jobs=args.max_jobs)
        print(json.dumps(result, ensure_ascii=False))
        return 0

    if args.command in ("job", "drain"):
        from .kvstore import KVStore
        from .telegram import Telegram
        from .worker import _engine_for, process_job

        if not cfg.uses_kv:
            print("إعدادات KV ناقصة (CF_ACCOUNT_ID / KV_NAMESPACE_ID / CF_API_TOKEN)", file=sys.stderr)
            return 2
        store = KVStore(cfg.cf_account_id, cfg.kv_namespace_id, cfg.cf_api_token)
        tg = Telegram(cfg.bot_token)
        engine = _engine_for(cfg)
        processed = 0
        if args.command == "job":
            job = json.loads(Path(args.payload_file).read_text(encoding="utf-8"))
            job.setdefault("created_at", "")
            chosen = formats_for(job)
            if chosen:
                cfg.output_formats = chosen        # send only what he asked for
            store.set_status(job["id"], "running")
            process_job(cfg, store, job, tg=tg, engine=engine)
            processed = 1
        else:
            for _ in range(args.max_jobs):
                job = store.claim_next(600)   # only jobs a dispatch has not started
                if job is None:
                    break
                process_job(cfg, store, job, tg=tg, engine=engine)
                processed += 1
        print(json.dumps({"processed": processed, "counts": store.counts()}, ensure_ascii=False))
        return 0

    if args.command == "status":
        store = make_store(cfg)
        print(json.dumps(store.counts(), ensure_ascii=False))
        return 0

    if args.command == "webhook":
        from .telegram import Telegram

        tg = Telegram(cfg.bot_token)
        if args.action == "delete":
            print(tg.delete_webhook())
            return 0
        url = args.url or f"{cfg.public_base_url.rstrip('/')}/telegram"
        if not cfg.webhook_secret:
            print("WEBHOOK_SECRET مش موجود", file=sys.stderr)
            return 2
        print(tg.set_webhook(url, cfg.webhook_secret))
        return 0

    if args.command == "transcribe":
        from .formats import DocMeta, write_docx, write_pdf, write_srt, write_txt
        from .audio import detect_silences, extract_chunk, plan_chunks, probe_duration
        from .terms import Vocabulary
        from .worker import _engine_for

        source = Path(args.file)
        if not source.exists():
            print(f"no such file: {source}", file=sys.stderr)
            return 2
        if args.engine:
            cfg.engine = args.engine
        if args.formats:
            cfg.output_formats = tuple(f.strip() for f in args.formats.split(",") if f.strip())
        out_dir = Path(args.out) if args.out else source.parent
        out_dir.mkdir(parents=True, exist_ok=True)

        engine = _engine_for(cfg)
        vocab = Vocabulary.load(cfg.terms_file)
        duration = probe_duration(source)
        pieces = plan_chunks(duration, cfg.chunk_seconds, detect_silences(source))
        texts, timed = [], []
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            for index, (start, length) in enumerate(pieces, start=1):
                print(f"chunk {index}/{len(pieces)}", file=sys.stderr)
                chunk = Path(tmp) / f"c{index}.mp3"
                extract_chunk(source, start, length, chunk)
                raw = engine.transcribe(chunk, length, vocab.english)
                texts.append(raw)
                timed.append((start, start + length, raw))
        from .stitch import dedupe_join

        text = dedupe_join(texts)
        words = len([w for w in text.split() if not w.startswith("[")])
        meta = DocMeta.now(source.stem, duration, mode="verbatim",
                           model=getattr(engine, "name", cfg.engine), words=words)
        meta.terms = tuple(vocab.detect_english(text))
        written = []
        if "txt" in cfg.output_formats:
            written.append(write_txt(out_dir / f"{source.stem}.txt", meta, text))
        if "srt" in cfg.output_formats:
            written.append(write_srt(out_dir / f"{source.stem}.srt", timed))
        if "docx" in cfg.output_formats:
            written.append(write_docx(out_dir / f"{source.stem}.docx", meta, text))
        if "pdf" in cfg.output_formats:
            sections = [(None if i == 0 else seg[0], seg[2]) for i, seg in enumerate(timed)]
            written.append(write_pdf(out_dir / f"{source.stem}.pdf", meta, sections))
        print(json.dumps({"files": [str(p) for p in written], "words": len(text.split()),
                          "terms": list(meta.terms)}, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
