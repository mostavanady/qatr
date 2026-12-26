"""Queue state in a JSON file, committed back to the repository.

This is the GitHub-Actions-only shape: no database, no server. One run reads the
file, handles new updates, processes a job, writes the file, and the workflow
commits it. Concurrency in the workflow guarantees only one run touches it.
"""
from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class JsonStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.state = self._load()

    # ---------- persistence ----------
    def _load(self) -> dict:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except ValueError:
                data = {}
        else:
            data = {}
        data.setdefault("offset", 0)
        data.setdefault("users", {})
        data.setdefault("jobs", [])
        return data

    def save(self) -> None:
        payload = json.dumps(self.state, ensure_ascii=False, indent=1, sort_keys=True)
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, dir=str(self.path.parent))
        handle.write(payload)
        handle.close()
        os.replace(handle.name, self.path)

    # ---------- users ----------
    def add_user(self, chat_id: int, username: str | None) -> None:
        user = self.state["users"].setdefault(str(chat_id), {"jobs_count": 0, "created_at": _now()})
        user["username"] = username or user.get("username", "")
        user["updated_at"] = _now()

    # ---------- jobs ----------
    def enqueue(self, chat_id: int, user_id: int | None, username: str | None, *,
                file_id: str | None = None, file_name: str | None = None,
                file_size: int | None = None, source_url: str | None = None,
                message_id: int | None = None) -> str:
        job_id = uuid.uuid4().hex[:16]
        self.state["jobs"].append({
            "id": job_id, "chat_id": chat_id, "user_id": user_id, "username": username or "",
            "file_id": file_id, "file_name": file_name, "file_size": file_size,
            "source_url": source_url, "status": "pending", "message_id": message_id,
            "attempts": 0, "error": None, "duration_s": None,
            "created_at": _now(), "updated_at": _now(),
        })
        user = self.state["users"].setdefault(str(chat_id), {"jobs_count": 0})
        user["jobs_count"] = int(user.get("jobs_count", 0)) + 1
        return job_id

    def _find(self, job_id: str) -> dict | None:
        for job in self.state["jobs"]:
            if job["id"] == job_id:
                return job
        return None

    def claim_next(self) -> dict | None:
        for job in self.state["jobs"]:
            if job["status"] == "pending":
                job["status"] = "running"
                job["attempts"] = int(job.get("attempts", 0)) + 1
                job["updated_at"] = _now()
                return dict(job)
        return None

    def set_status(self, job_id: str, status: str, *, error: str | None = None,
                   duration: float | None = None) -> None:
        job = self._find(job_id)
        if not job:
            return
        job["status"] = status
        job["error"] = error
        if duration is not None:
            job["duration_s"] = duration
        job["updated_at"] = _now()

    def get(self, job_id: str) -> dict | None:
        job = self._find(job_id)
        return dict(job) if job else None

    def counts(self) -> dict:
        out: dict[str, int] = {}
        for job in self.state["jobs"]:
            out[job["status"]] = out.get(job["status"], 0) + 1
        return out

    def pending_position(self, job_id: str) -> int:
        job = self._find(job_id)
        if not job:
            return 0
        return sum(1 for j in self.state["jobs"]
                   if j["status"] == "pending" and j["created_at"] <= job["created_at"])

    def stats(self, chat_id: int) -> dict:
        user = self.state["users"].get(str(chat_id), {})
        done = sum(1 for j in self.state["jobs"] if j["chat_id"] == chat_id and j["status"] == "done")
        return {"total": int(user.get("jobs_count", 0)), "done": done}

    # ---------- housekeeping ----------
    def prune(self, keep_days: int = 14) -> int:
        """Drop finished jobs older than `keep_days` so the file stays small."""
        from datetime import timedelta

        cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat()
        before = len(self.state["jobs"])
        self.state["jobs"] = [
            j for j in self.state["jobs"]
            if j["status"] in ("pending", "running") or j.get("updated_at", "") >= cutoff
        ]
        return before - len(self.state["jobs"])
