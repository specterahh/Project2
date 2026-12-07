"""任务记录放在程序旁边的 office_tasks.sqlite。

重启之后还能看到任务、追问和交付物。密钥不写进这个文件。
文件读不了或写不了时，给出人能看懂的原因，不把页面弄没。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from pathlib import Path

STORE_NAME = "office_tasks.sqlite"
_KEY_PATTERN = re.compile(r"sk-[A-Za-z0-9_\-]{8,}")


class StoreError(Exception):
    pass


class TaskStore:
    def __init__(self, path: str | Path | None):
        self.path = None if path is None else Path(path)
        self.error = ""
        self._memory: dict[str, str] | None = {} if path is None else None
        self._lock = threading.Lock()
        if self.path is not None and self.path.exists():
            self._probe()

    def save_task(self, task) -> None:
        if self.error and self._memory is None:
            raise StoreError(self.error)
        secret = getattr(task, "api_key", "") or ""
        try:
            record = _scrub(task.to_record(), secret)
            payload = json.dumps(record, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise StoreError("任务记录没有保存成功：这条任务里有没法保存的内容。") from exc
        with self._lock:
            if self._memory is not None:
                self._memory[record["id"]] = payload
                return
            self._write(record["id"], str(record.get("created_at") or ""), payload)

    def load_records(self) -> list[dict]:
        if self.error and self._memory is None:
            return []
        with self._lock:
            blobs = self._read_all()
        records = []
        bad = 0
        for blob in blobs:
            try:
                record = json.loads(blob)
            except json.JSONDecodeError:
                bad += 1
                continue
            if isinstance(record, dict) and record.get("id"):
                records.append(record)
            else:
                bad += 1
        if bad and not self.error:
            self.error = "有一条任务记录读不了，其余的还在。已经写在工作区里的文件不受影响。"
        records.sort(key=lambda item: str(item.get("created_at") or ""))
        return records

    def _probe(self) -> None:
        try:
            with self._connect() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS tasks ("
                    "id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload TEXT NOT NULL)"
                )
        except sqlite3.DatabaseError:
            self.error = _corrupt_message(self.path)
        except OSError as exc:
            self.error = f"任务记录读不了：{exc}。看看程序旁边的文件夹有没有写入权限。"

    def _write(self, task_id: str, created_at: str, payload: str) -> None:
        try:
            if self.path is None:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS tasks ("
                    "id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload TEXT NOT NULL)"
                )
                conn.execute(
                    "INSERT INTO tasks (id, created_at, payload) VALUES (?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET created_at = excluded.created_at, payload = excluded.payload",
                    (task_id, created_at, payload),
                )
        except sqlite3.DatabaseError as exc:
            self.error = _corrupt_message(self.path)
            raise StoreError(self.error) from exc
        except OSError as exc:
            message = f"任务记录没有保存成功：{exc}。看看程序旁边的文件夹有没有写入权限。"
            self.error = message
            raise StoreError(message) from exc

    def _read_all(self) -> list[str]:
        if self._memory is not None:
            return list(self._memory.values())
        if self.path is None or not self.path.exists():
            return []
        try:
            with self._connect() as conn:
                rows = conn.execute("SELECT payload FROM tasks ORDER BY created_at ASC, rowid ASC").fetchall()
        except sqlite3.DatabaseError:
            self.error = _corrupt_message(self.path)
            return []
        except OSError as exc:
            self.error = f"任务记录读不了：{exc}。看看程序旁边的文件夹有没有读取权限。"
            return []
        return [row[0] for row in rows if row and isinstance(row[0], str)]

    def _connect(self) -> sqlite3.Connection:
        if self.path is None:
            raise StoreError("任务记录没有放到文件里。")
        return sqlite3.connect(self.path, timeout=10)


def _corrupt_message(path: Path | None) -> str:
    name = path.name if path is not None else STORE_NAME
    where = str(path) if path is not None else name
    return (
        f"任务记录读不了：{name} 不是能用的记录文件。文件在 {where}。"
        "可以把它移走，重新打开后会重新记录。已经写在工作区里的文件还在。"
    )


def _scrub(value, secret: str):
    if isinstance(value, str):
        text = value
        if secret and len(secret) >= 8:
            text = text.replace(secret, "sk-…")
        return _KEY_PATTERN.sub("sk-…", text)
    if isinstance(value, list):
        return [_scrub(item, secret) for item in value]
    if isinstance(value, dict):
        return {key: _scrub(item, secret) for key, item in value.items()}
    return value
