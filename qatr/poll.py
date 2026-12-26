"""Polling worker for the GitHub-Actions-only shape.

One run does three things and exits:
1. reads new updates with getUpdates (offset kept in the state file),
2. answers commands and queues any recording,
3. processes one queued job, then the workflow commits the state file back.

Cost of this shape, plainly: a few minutes of latency per job (the schedule is
every 5 minutes and GitHub can start late), and queue state lives in git instead
of a database.
"""
from __future__ import annotations

import logging
from pathlib import Path

from .config import BOT_API_DOWNLOAD_LIMIT_MB, Config
from .jsonstore import JsonStore
from .telegram import Telegram, TelegramError

log = logging.getLogger("qatr.poll")

TEXT = {
    "start": (
        "أهلاً، أنا قَطْر 👋\n"
        "ابعتلي تسجيل المحاضرة وأرجّعلك:\n"
        "• التفريغ نص TXT\n• ملف Word\n• ترجمة بتوقيتات SRT\n• PDF منسّق\n"
        "والمصطلحات العلمية بالإنجليزي زي ما المحاضر قالها.\n\n"
        "الملف لحد ٢٠ ميجا — لو أكبر ابعته Voice Note أو لينك مباشر.\n"
        "/status حالة طلباتك • /cancel تلغي آخر طلب"
    ),
    "help": (
        "ابعت تسجيل المحاضرة (Voice Note أو ملف صوت/فيديو لحد ٢٠ ميجا) أو لينك مباشر للملف.\n"
        "الحد ١٢٠ دقيقة للتسجيل.\n/status • /cancel"
    ),
    "too_big": (
        "الملف {size:.0f} ميجا، وتليجرام مش بيسمح للبوت ينزّل أكتر من "
        f"{BOT_API_DOWNLOAD_LIMIT_MB} ميجا.\n"
        "أسهل حل: ابعته Voice Note (تليجرام بيضغطه تلقائي)، أو اضغطه، أو ابعت لينك مباشر."
    ),
    "received": "استلمت التسجيل ✅ رقم طلبك {pos} في الطابور. هبدأ أفّرغه وأبعتلك الملفات.",
    "link": "استلمت اللينك ✅ رقم طلبك {pos} في الطابور.",
    "no_audio": "ده مش ملف صوت. ابعته mp3 أو m4a أو ogg أو wav، أو فيديو فيه صوت.",
    "nothing": "مفيش طلبات شغالة عندك.",
    "cancelled": "تمام، شلت آخر طلب لسه ما بدأش.",
}

AUDIO_EXT = (".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac",
             ".amr", ".3gp", ".mp4", ".mov", ".mkv", ".webm")


def _file_from(message: dict) -> dict | None:
    document = message.get("document")
    if document:
        mime = (document.get("mime_type") or "").lower()
        name = document.get("file_name") or ""
        if mime.startswith(("audio/", "video/")) or name.lower().endswith(AUDIO_EXT):
            return {"file_id": document["file_id"], "file_name": name or "lecture.m4a",
                    "file_size": document.get("file_size") or 0}
        return None
    for key, default in (("audio", "lecture.mp3"), ("voice", "voice.ogg"), ("video", "lecture.mp4")):
        media = message.get(key)
        if media:
            return {"file_id": media["file_id"],
                    "file_name": media.get("file_name") or default,
                    "file_size": media.get("file_size") or 0}
    return None


def handle_update(cfg: Config, tg: Telegram, store: JsonStore, update: dict) -> None:
    message = update.get("message") or update.get("edited_message")
    if not message:
        return
    chat_id = message["chat"]["id"]
    sender = message.get("from") or {}
    text = (message.get("text") or "").strip()
    store.add_user(chat_id, sender.get("username"))

    if text.startswith(("/start", "/help")):
        tg.send_message(chat_id, TEXT["start"] if text.startswith("/start") else TEXT["help"])
        return
    if text.startswith("/status"):
        counts = store.counts()
        stats = store.stats(chat_id)
        if not counts.get("pending") and not counts.get("running"):
            tg.send_message(chat_id, TEXT["nothing"])
        else:
            tg.send_message(chat_id, (
                f"في الطابور: {counts.get('pending', 0)} • بيتفرّغ دلوقتي: {counts.get('running', 0)}\n"
                f"خلصلك قبل كده: {stats['done']} تسجيل."))
        return
    if text.startswith("/cancel"):
        pending = [j for j in store.state["jobs"] if j["chat_id"] == chat_id and j["status"] == "pending"]
        if not pending:
            tg.send_message(chat_id, TEXT["nothing"])
            return
        store.set_status(pending[-1]["id"], "failed", error="cancelled")
        tg.send_message(chat_id, TEXT["cancelled"])
        return

    media = _file_from(message)
    if media:
        if media["file_size"] > BOT_API_DOWNLOAD_LIMIT_MB * 1024 * 1024:
            tg.send_message(chat_id, TEXT["too_big"].format(size=media["file_size"] / (1024 ** 2)))
            return
        job_id = store.enqueue(chat_id, sender.get("id"), sender.get("username"),
                               file_id=media["file_id"], file_name=media["file_name"],
                               file_size=media["file_size"], message_id=message["message_id"])
        tg.send_message(chat_id, TEXT["received"].format(pos=store.pending_position(job_id)))
        return

    if text.startswith(("http://", "https://")) and " " not in text:
        job_id = store.enqueue(chat_id, sender.get("id"), sender.get("username"),
                               source_url=text, file_name="lecture", message_id=message["message_id"])
        tg.send_message(chat_id, TEXT["link"].format(pos=store.pending_position(job_id)))
        return

    tg.send_message(chat_id, TEXT["help"] if text else TEXT["no_audio"])


def poll_once(cfg: Config, state_path: Path | str, max_jobs: int = 1,
              fetch_limit: int = 25) -> dict:
    from .worker import process_job, _engine_for

    store = JsonStore(state_path)
    tg = Telegram(cfg.bot_token)

    try:
        tg.delete_webhook()          # getUpdates and a webhook cannot coexist
    except TelegramError:
        pass

    updates = tg.get_updates(offset=store.state["offset"] or None, timeout=0)
    for update in updates[:fetch_limit]:
        try:
            handle_update(cfg, tg, store, update)
        except Exception:            # noqa: BLE001 - one bad update must not stop the run
            log.exception("update %s failed", update.get("update_id"))
        store.state["offset"] = int(update["update_id"]) + 1

    processed = 0
    engine = None
    for _ in range(max_jobs):
        job = store.claim_next()
        if job is None:
            break
        if engine is None:
            engine = _engine_for(cfg)
        process_job(cfg, store, job, tg=tg, engine=engine)
        processed += 1

    pruned = store.prune()
    store.save()
    return {"updates": len(updates), "processed": processed, "pruned": pruned,
            "counts": store.counts(), "offset": store.state["offset"]}
