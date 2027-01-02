"""Thin Telegram Bot API client (no framework, no long-polling requirement)."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import requests


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, token: str, timeout: int = 120, base_url: str | None = None):
        if not token:
            raise TelegramError("empty bot token")
        # A self-hosted Bot API server lifts the 20 MB download cap; the cloud
        # API stays the default so nothing depends on that server being up.
        root = (base_url or os.environ.get("TELEGRAM_API_BASE") or "https://api.telegram.org").rstrip("/")
        self.base = f"{root}/bot{token}"
        self.file_base = f"{root}/file/bot{token}"
        self.timeout = timeout

    # ---------- plumbing ----------
    def _call(self, method: str, **params) -> dict:
        response = requests.post(f"{self.base}/{method}", data=params, timeout=self.timeout)
        try:
            payload = response.json()
        except ValueError as exc:
            raise TelegramError(f"{method}: غير JSON ({response.status_code})") from exc
        if not payload.get("ok"):
            raise TelegramError(f"{method}: {payload.get('description')} ({payload.get('error_code')})")
        return payload["result"]

    # ---------- files ----------
    def get_file(self, file_id: str) -> tuple[str, int]:
        result = self._call("getFile", file_id=file_id)
        return result["file_path"], int(result.get("file_size") or 0)

    def download(self, file_path: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if file_path.startswith("/"):        # a local Bot API server stores it on this disk
            shutil.copyfile(file_path, dest)
            return dest
        # A 250 MB recording can stall for minutes on a busy local server; the read
        # timeout is time between bytes, so give downloads their own longer one.
        with requests.get(f"{self.file_base}/{file_path}", stream=True,
                          timeout=max(self.timeout, 300)) as response:
            if response.status_code != 200:
                raise TelegramError(f"تنزيل الملف فشل: HTTP {response.status_code}")
            with dest.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=1 << 20):
                    handle.write(chunk)
        return dest

    # ---------- messages ----------
    def send_message(self, chat_id: int | str, text: str, reply_markup: dict | None = None) -> dict:
        params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if reply_markup:
            params["reply_markup"] = json.dumps(reply_markup)
        return self._call("sendMessage", **params)

    def edit_message(self, chat_id: int | str, message_id: int, text: str) -> None:
        try:
            self._call("editMessageText", chat_id=chat_id, message_id=message_id, text=text)
        except TelegramError:
            pass          # "message is not modified" and similar are harmless

    def send_document(self, chat_id: int | str, path: Path, filename: str | None = None,
                      caption: str | None = None) -> dict:
        with path.open("rb") as handle:
            response = requests.post(
                f"{self.base}/sendDocument",
                data={"chat_id": chat_id, "caption": caption or ""},
                files={"document": (filename or path.name, handle)},
                timeout=self.timeout,
            )
        payload = response.json()
        if not payload.get("ok"):
            raise TelegramError(f"sendDocument: {payload.get('description')}")
        return payload["result"]

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            self._call("answerCallbackQuery", callback_query_id=callback_id, text=text)
        except TelegramError:
            pass

    # ---------- webhook / polling ----------
    def set_webhook(self, url: str, secret: str) -> bool:
        return bool(self._call("setWebhook", url=url, secret_token=secret,
                               allowed_updates=json.dumps(["message", "callback_query"])))

    def delete_webhook(self) -> bool:
        return bool(self._call("deleteWebhook"))

    def get_updates(self, offset: int | None = None, timeout: int = 30) -> list[dict]:
        params = {"timeout": timeout}
        if offset is not None:
            params["offset"] = offset
        return self._call("getUpdates", **params)
