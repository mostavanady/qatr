"""Queue and job state.

Two backends behind one interface:
* SQLite  - local runs, tests, and a single long-running worker.
* D1      - the serverless shape: a Cloudflare Worker takes the webhook and
            writes the row, a GitHub Actions run picks it up later.

Both speak the same SQL, so the queries live here once.
"""
from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

import requests

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    chat_id     INTEGER PRIMARY KEY,
    username    TEXT,
    jobs_count  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    chat_id     INTEGER NOT NULL,
    user_id     INTEGER,
    username    TEXT,
    file_id     TEXT,
    file_name   TEXT,
    file_size   INTEGER,
    source_url  TEXT,
    status      TEXT NOT NULL,          -- pending | running | done | failed
    message_id  INTEGER,
    attempts    INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    duration_s  REAL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created_at);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store(Protocol):
    def add_user(self, chat_id: int, username: str | None) -> None: ...
    def enqueue(self, chat_id: int, user_id: int | None, username: str | None, *,
                file_id: str | None = None, file_name: str | None = None,
                file_size: int | None = None, source_url: str | None = None,
                message_id: int | None = None) -> str: ...
    def claim_next(self) -> dict | None: ...
    def set_status(self, job_id: str, status: str, *, error: str | None = None,
                   duration: float | None = None) -> None: ...
    def get(self, job_id: str) -> dict | None: ...
    def counts(self) -> dict: ...
    def pending_position(self, job_id: str) -> int: ...
    def stats(self, chat_id: int) -> dict: ...


class SQLiteStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def _rows(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def _exec(self, sql: str, params: tuple = ()) -> None:
        with self._lock:
            self.conn.execute(sql, params)
            self.conn.commit()

    def add_user(self, chat_id: int, username: str | None) -> None:
        self._exec(
            "INSERT INTO users (chat_id, username, created_at, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET username=COALESCE(excluded.username, users.username), "
            "updated_at=excluded.updated_at",
            (chat_id, username, _now(), _now()),
        )

    def enqueue(self, chat_id: int, user_id: int | None, username: str | None, *,
                file_id: str | None = None, file_name: str | None = None,
                file_size: int | None = None, source_url: str | None = None,
                message_id: int | None = None) -> str:
        job_id = uuid.uuid4().hex[:16]
        self._exec(
            "INSERT INTO jobs (id, chat_id, user_id, username, file_id, file_name, file_size, source_url,"
            " status, message_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, chat_id, user_id, username, file_id, file_name, file_size, source_url,
             "pending", message_id, _now(), _now()),
        )
        self._exec("UPDATE users SET jobs_count=jobs_count+1, updated_at=? WHERE chat_id=?",
                   (_now(), chat_id))
        return job_id

    def claim_next(self) -> dict | None:
        rows = self._rows(
            "SELECT * FROM jobs WHERE status='pending' ORDER BY created_at LIMIT 1"
        )
        if not rows:
            return None
        job = rows[0]
        self._exec(
            "UPDATE jobs SET status='running', attempts=attempts+1, updated_at=? WHERE id=?",
            (_now(), job["id"]),
        )
        job["status"] = "running"
        return job

    def set_status(self, job_id: str, status: str, *, error: str | None = None,
                   duration: float | None = None) -> None:
        self._exec(
            "UPDATE jobs SET status=?, error=?, duration_s=COALESCE(?, duration_s), updated_at=? WHERE id=?",
            (status, error, duration, _now(), job_id),
        )

    def get(self, job_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM jobs WHERE id=?", (job_id,))
        return rows[0] if rows else None

    def counts(self) -> dict:
        return {r["status"]: r["c"] for r in
                self._rows("SELECT status, COUNT(*) c FROM jobs GROUP BY status")}

    def pending_position(self, job_id: str) -> int:
        rows = self._rows(
            "SELECT COUNT(*) c FROM jobs WHERE status='pending' AND created_at <= "
            "(SELECT created_at FROM jobs WHERE id=?)", (job_id,))
        return int(rows[0]["c"]) if rows else 0

    def stats(self, chat_id: int) -> dict:
        rows = self._rows("SELECT jobs_count FROM users WHERE chat_id=?", (chat_id,))
        done = self._rows("SELECT COUNT(*) c FROM jobs WHERE chat_id=? AND status='done'", (chat_id,))
        return {"total": rows[0]["jobs_count"] if rows else 0, "done": done[0]["c"] if done else 0}


class D1Store:
    """Cloudflare D1 over its HTTP API. Same SQL, same interface."""

    endpoint = "https://api.cloudflare.com/client/v4/accounts/{account}/d1/database/{db}/query"

    def __init__(self, account_id: str, database_id: str, api_token: str):
        self.url = self.endpoint.format(account=account_id, db=database_id)
        self.token = api_token
        self._query("CREATE TABLE IF NOT EXISTS users (chat_id INTEGER PRIMARY KEY, username TEXT,"
                    " jobs_count INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
        self._query("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL,"
                    " user_id INTEGER, username TEXT, file_id TEXT, file_name TEXT, file_size INTEGER,"
                    " source_url TEXT, status TEXT NOT NULL, message_id INTEGER,"
                    " attempts INTEGER NOT NULL DEFAULT 0, error TEXT, duration_s REAL,"
                    " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")

    def _query(self, sql: str, params: list | None = None) -> list[dict]:
        response = requests.post(
            self.url,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            json={"sql": sql, "params": params or []},
            timeout=30,
        )
        payload = response.json()
        if not payload.get("success"):
            raise RuntimeError(f"D1: {payload.get('errors')}")
        result = payload["result"]
        first = result[0] if isinstance(result, list) else result
        return first.get("results", []) if isinstance(first, dict) else []

    def add_user(self, chat_id: int, username: str | None) -> None:
        self._query("INSERT INTO users (chat_id, username, created_at, updated_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(chat_id) DO UPDATE SET username=excluded.username, updated_at=excluded.updated_at",
                    [chat_id, username, _now(), _now()])

    def enqueue(self, chat_id: int, user_id: int | None, username: str | None, *,
                file_id: str | None = None, file_name: str | None = None,
                file_size: int | None = None, source_url: str | None = None,
                message_id: int | None = None) -> str:
        job_id = uuid.uuid4().hex[:16]
        self._query("INSERT INTO jobs (id, chat_id, user_id, username, file_id, file_name, file_size,"
                    " source_url, status, message_id, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,'pending',?,?,?)",
                    [job_id, chat_id, user_id, username, file_id, file_name, file_size, source_url,
                     message_id, _now(), _now()])
        self._query("UPDATE users SET jobs_count=jobs_count+1, updated_at=? WHERE chat_id=?",
                    [_now(), chat_id])
        return job_id

    def claim_next(self) -> dict | None:
        rows = self._query("SELECT * FROM jobs WHERE status='pending' ORDER BY created_at LIMIT 1")
        if not rows:
            return None
        job = rows[0]
        self._query("UPDATE jobs SET status='running', attempts=attempts+1, updated_at=? WHERE id=?",
                    [_now(), job["id"]])
        job["status"] = "running"
        return job

    def set_status(self, job_id: str, status: str, *, error: str | None = None,
                   duration: float | None = None) -> None:
        self._query("UPDATE jobs SET status=?, error=?, duration_s=COALESCE(?, duration_s), updated_at=? WHERE id=?",
                    [status, error, duration, _now(), job_id])

    def get(self, job_id: str) -> dict | None:
        rows = self._query("SELECT * FROM jobs WHERE id=?", [job_id])
        return rows[0] if rows else None

    def counts(self) -> dict:
        return {r["status"]: r["c"] for r in
                self._query("SELECT status, COUNT(*) c FROM jobs GROUP BY status")}

    def pending_position(self, job_id: str) -> int:
        rows = self._query("SELECT COUNT(*) c FROM jobs WHERE status='pending' AND created_at <= "
                           "(SELECT created_at FROM jobs WHERE id=?)", [job_id])
        return int(rows[0]["c"]) if rows else 0

    def stats(self, chat_id: int) -> dict:
        rows = self._query("SELECT jobs_count FROM users WHERE chat_id=?", [chat_id])
        done = self._query("SELECT COUNT(*) c FROM jobs WHERE chat_id=? AND status='done'", [chat_id])
        return {"total": rows[0]["jobs_count"] if rows else 0, "done": done[0]["c"] if done else 0}


def make_store(cfg) -> Store:
    if cfg.uses_d1:
        return D1Store(cfg.d1_account_id, cfg.d1_database_id, cfg.d1_api_token)
    return SQLiteStore(cfg.sqlite_path)
