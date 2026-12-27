"""Polling front door for the GitHub-Actions-only shape.

One run reads new updates, queues any recording, processes one queued job and
exits; the workflow commits the state file back. The bot sends nothing when a
recording arrives - it answers only when something went wrong.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from .config import BOT_API_DOWNLOAD_LIMIT_MB, Config
from .jsonstore import JsonStore
from .telegram import Telegram, TelegramError

log = logging.getLogger("qatr.poll")

HELLO = "أهلاً، أنا قَطْر — ابعت أو حوّل المحاضرة وأنا أرجّعلك النص جاهز للمذاكرة."
WORKING = "بفرّغ الريكورد…"
NOT_AUDIO = "ده مش ملف صوت. ابعته mp3 أو m4a أو ogg أو wav، أو فيديو فيه صوت."
TOO_BIG = ("الملف {size:.0f} ميجا، وتليجرام مش بيسمح للبوت ينزّل أكتر من "
           f"{BOT_API_DOWNLOAD_LIMIT_MB} ميجا.\n"
           "ابعته Voice Note (تليجرام بيضغطه تلقائي) أو اضغطه وابعته تاني.")

AUDIO_EXT = (".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac",
             ".amr", ".3gp", ".mp4", ".mov", ".mkv", ".webm")


def _file_from(message: dict) -> dict | None:
    """The recording inside a Telegram message, if there is one."""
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
    """Queue the recording in this update, or say why it cannot be used."""
    message = update.get("message") or update.get("edited_message")
    if not message:
        return
    chat_id = message["chat"]["id"]
    sender = message.get("from") or {}
    text = (message.get("text") or "").strip()
    store.add_user(chat_id, sender.get("username"))

    if text.startswith(("/start", "/help")):
        tg.send_message(chat_id, HELLO)
        return

    media = _file_from(message)
    if media is None:
        tg.send_message(chat_id, NOT_AUDIO)
        return
    if media["file_size"] > BOT_API_DOWNLOAD_LIMIT_MB * 1024 * 1024:
        tg.send_message(chat_id, TOO_BIG.format(size=media["file_size"] / (1024 ** 2)))
        return
    store.enqueue(chat_id, sender.get("id"), sender.get("username"),
                  file_id=media["file_id"], file_name=media["file_name"],
                  file_size=media["file_size"], message_id=message["message_id"])
    tg.send_message(chat_id, WORKING)


def poll_once(cfg: Config, state_path: Path | str, max_jobs: int = 1,
              fetch_limit: int = 25) -> dict:
    """Read the updates, queue the recordings, run one job, save the state."""
    from .worker import _engine_for, process_job

    store = JsonStore(state_path)
    tg = Telegram(cfg.bot_token)

    # getUpdates and a webhook cannot coexist; deleting a live webhook here would
    # take the bot's front door down, so only do it when polling is the plan.
    if os.environ.get("QATR_ALLOW_POLL") == "1":
        try:
            tg.delete_webhook()
        except TelegramError:
            pass

    updates = tg.get_updates(offset=store.state["offset"] or None, timeout=0)
    for update in updates[:fetch_limit]:
        try:
            handle_update(cfg, tg, store, update)
        except Exception:                # noqa: BLE001 - one bad update must not stop the run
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
