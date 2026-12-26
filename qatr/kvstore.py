"""Job queue in Cloudflare KV.

The Worker takes the Telegram webhook, answers instantly and drops the job here;
a GitHub Actions run picks it up (woken by a repository_dispatch, with a slow
cron as the safety net). KV keys carry the status so counting never needs reads:
``job:<status>:<created_at>:<id>``.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import requests

STATUSES = ("pending", "running", "done", "failed")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class KVStore:
    def __init__(self, account_id: str, namespace_id: str, api_token: str):
        self.base = (f"https://api.cloudflare.com/client/v4/accounts/{account_id}"
                     f"/storage/kv/namespaces/{namespace_id}")
        self.token = api_token

    @property
    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    # ---------- primitives ----------
    def _keys(self, prefix: str, limit: int = 100) -> list[str]:
        out: list[str] = []
        cursor = None
        while True:
            params = {"prefix": prefix, "limit": limit}
            if cursor:
                params["cursor"] = cursor
            response = requests.get(f"{self.base}/keys", headers=self._headers,
                                    params=params, timeout=30)
            response.raise_for_status()
            body = response.json()
            out.extend(item["name"] for item in body.get("result") or [])
            cursor = (body.get("result_info") or {}).get("cursor")
            if not cursor or len(out) >= limit:
                return out

    def _get(self, key: str) -> dict | None:
        response = requests.get(f"{self.base}/values/{key}", headers=self._headers, timeout=30)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        try:
            return json.loads(response.text)
        except ValueError:
            return None

    def _put(self, key: str, value: dict) -> None:
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        response = requests.put(f"{self.base}/values/{key}", headers=self._headers,
                                data=payload, timeout=30)
        response.raise_for_status()

    def _delete(self, key: str) -> None:
        requests.delete(f"{self.base}/values/{key}", headers=self._headers, timeout=30)

    # ---------- Store interface used by worker.process_job ----------
    def add_user(self, chat_id: int, username: str | None) -> None:
        self._put(f"user:{chat_id}", {"chat_id": chat_id, "username": username or "", "updated_at": _now()})

    def enqueue(self, chat_id: int, user_id: int | None, username: str | None, *,
                file_id: str | None = None, file_name: str | None = None,
                file_size: int | None = None, source_url: str | None = None,
                message_id: int | None = None) -> str:
        import uuid

        job = {"id": uuid.uuid4().hex[:16], "chat_id": chat_id, "user_id": user_id,
               "username": username or "", "file_id": file_id, "file_name": file_name,
               "file_size": file_size, "source_url": source_url, "message_id": message_id,
               "status": "pending", "created_at": _now()}
        self._put(f"job:pending:{job['created_at']}:{job['id']}", job)
        return job["id"]

    def claim_next(self, min_age_seconds: int = 0) -> dict | None:
        """Oldest pending job. `min_age_seconds` skips a job a dispatch is already starting."""
        cutoff = datetime.now(timezone.utc).timestamp() - min_age_seconds
        for key in self._keys("job:pending:"):
            job = self._get(key)
            if min_age_seconds:
                try:
                    created = datetime.strptime(job.get("created_at", ""), "%Y-%m-%dT%H:%M:%SZ")
                    if created.replace(tzinfo=timezone.utc).timestamp() > cutoff:
                        continue
                except (TypeError, ValueError):
                    pass
            self._delete(key)
            if not job:
                continue
            job["status"] = "running"
            self._put(f"job:running:{job.get('created_at') or _now()}:{job['id']}", job)
            return job
        return None

    def set_status(self, job_id: str, status: str, *, error: str | None = None,
                   duration: float | None = None) -> None:
        for prefix in ("job:running:", "job:pending:"):
            for key in self._keys(prefix):
                if not key.endswith(f":{job_id}"):
                    continue
                job = self._get(key) or {"id": job_id, "created_at": _now()}
                self._delete(key)
                job["status"] = status
                job["error"] = error
                job["updated_at"] = _now()
                if duration is not None:
                    job["duration_s"] = duration
                self._put(f"job:{status}:{job.get('created_at') or _now()}:{job_id}", job)
                if status in ("done", "failed"):
                    self._finish(job, status, duration)
                return

    def _finish(self, job: dict, status: str, duration: float | None) -> None:
        """Free the user's slot and record the audio minutes they used today."""
        chat_id = job.get("chat_id")
        if chat_id is None:
            return
        self._delete(f"active:{chat_id}")
        if status != "done" or not duration:
            return
        key = f"usage:{chat_id}:{_today()}"
        current = self._get(key) or {}
        self._put(key, {
            "seconds": float(current.get("seconds") or 0) + float(duration),
            "jobs": int(current.get("jobs") or 0) + 1,
        })

    def get(self, job_id: str) -> dict | None:
        for status in STATUSES:
            for key in self._keys(f"job:{status}:"):
                if key.endswith(f":{job_id}"):
                    return self._get(key)
        return None

    def counts(self) -> dict:
        return {status: len(self._keys(f"job:{status}:")) for status in STATUSES}

    def pending_position(self, job_id: str) -> int:
        return len(self._keys("job:pending:"))

    def stats(self, chat_id: int) -> dict:
        return {"total": 0, "done": len(self._keys("job:done:"))}
