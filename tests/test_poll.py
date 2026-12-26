"""Offline test of the GitHub-Actions polling shape: no network, no token.

It proves the part that has no second chance in production: updates are read
once, answered, queued, one job is processed, and the state file advances so the
next run does not repeat any of it.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from qatr.config import Config  # noqa: E402
from qatr.jsonstore import JsonStore  # noqa: E402
from qatr import poll as poll_module  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS  " if ok else "FAIL  ") + name + (f"   [{detail}]" if detail else ""))
    if not ok:
        FAILS.append(name)


def make_audio(path: Path, duration: int = 300) -> None:
    graph = "volume=enable='lt(mod(t,120),2)':volume=0"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", f"sine=frequency=440:sample_rate=16000:duration={duration}",
         "-af", graph, "-c:a", "libmp3lame", "-b:a", "32k", str(path)],
        check=True,
    )


class FakeTelegram:
    def __init__(self, updates: list[dict], source: Path):
        self.updates = updates
        self.source = source
        self.sent: list[str] = []
        self.documents: list[str] = []
        self.edits: list[str] = []
        self.deleted_webhook = False

    # polling
    def delete_webhook(self):
        self.deleted_webhook = True
        return True

    def get_updates(self, offset=None, timeout=0):
        if offset is None:
            return list(self.updates)
        return [u for u in self.updates if u["update_id"] >= offset]

    # messaging
    def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append(text)
        return {"message_id": len(self.sent)}

    def edit_message(self, chat_id, message_id, text):
        self.edits.append(text)

    def send_document(self, chat_id, path, filename=None, caption=None):
        self.documents.append(Path(path).name)
        return {"ok": True}

    # files
    def get_file(self, file_id):
        return "fake/path.mp3", self.source.stat().st_size

    def download(self, file_path, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.source, dest)
        return dest


class FakeEngine:
    name = "fake"

    def transcribe(self, path, seconds, terms):
        return "النهاردة هنتكلم عن الروتي تركف والامبانجمنت سندروم."


def update(update_id: int, **message) -> dict:
    base = {"message_id": update_id, "chat": {"id": 42}, "from": {"id": 42, "username": "mostafa"}}
    base.update(message)
    return {"update_id": update_id, "message": base}


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="qatr-poll-"))
    try:
        audio = tmp / "lecture.mp3"
        make_audio(audio)
        state = tmp / "state" / "queue.json"

        updates = [
            update(100, text="/start"),
            update(101, document={"file_id": "F1", "file_name": "محاضرة.mp3",
                                  "file_size": audio.stat().st_size, "mime_type": "audio/mpeg"}),
        ]
        fake = FakeTelegram(updates, audio)
        poll_module.Telegram = lambda *a, **k: fake           # no network
        poll_module._engine_for = lambda cfg: FakeEngine() if hasattr(poll_module, "_engine_for") else None
        import qatr.worker as worker_module
        worker_module._engine_for = lambda cfg: FakeEngine()

        cfg = Config(bot_token="x", work_dir=tmp / "work", chunk_seconds=120)
        (tmp / "work").mkdir(exist_ok=True)

        os.environ["QATR_ALLOW_POLL"] = "1"   # polling must ask before clearing a webhook
        result = poll_module.poll_once(cfg, state, max_jobs=1)
        check("start was answered", any("قَطْر" in m for m in fake.sent), str(fake.sent[:1]))
        check("recording was queued and acknowledged",
              any("استلمت التسجيل" in m for m in fake.sent), str(fake.sent[-1:]))
        check("one job processed", result["processed"] == 1, str(result))
        check("four files delivered", len(fake.documents) == 4, str(fake.documents))
        check("state file written", state.exists())
        check("webhook cleared before polling", fake.deleted_webhook)

        saved = JsonStore(state)
        check("offset advanced past both updates", saved.state["offset"] == 102, str(saved.state["offset"]))
        check("job recorded as done", saved.counts().get("done") == 1, str(saved.counts()))

        # second run: nothing new, nothing queued
        fake2 = FakeTelegram(updates, audio)
        poll_module.Telegram = lambda *a, **k: fake2
        result2 = poll_module.poll_once(cfg, state, max_jobs=1)
        check("second run sees no new updates", result2["updates"] == 0, str(result2))
        check("second run processes nothing", result2["processed"] == 0, str(result2))
        check("no duplicate messages", not fake2.sent, str(fake2.sent))

        # a too-big file is refused at the door
        big = FakeTelegram([update(200, document={"file_id": "F2", "file_name": "big.m4a",
                                                  "file_size": 40 * 1024 * 1024,
                                                  "mime_type": "audio/mp4"})], audio)
        poll_module.Telegram = lambda *a, **k: big
        poll_module.poll_once(cfg, tmp / "state2" / "queue.json", max_jobs=1)
        check("oversized file refused politely", any("Voice Note" in m for m in big.sent), str(big.sent))
        check("nothing transcribed for it", not big.documents)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILS:
        print(f"{len(FAILS)} check(s) failed: {FAILS}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
