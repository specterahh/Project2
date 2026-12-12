"""任务、事件和对话放在程序旁边的 office_tasks.sqlite。

重启之后还能看到任务、过程、说过的话和交付物。密钥不写进这个文件。
文件读不了或写不了时，给出人能看懂的原因，不把页面弄没。

状态变化或新事件只更新/追加改动的部分，不再每次删掉整表事件再重写。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

STORE_NAME = "office_tasks.sqlite"
_KEY_PATTERN = re.compile(r"sk-[A-Za-z0-9_\-]{8,}")
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS tasks ("
    "id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS events ("
    "task_id TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, "
    "PRIMARY KEY (task_id, seq))",
    "CREATE TABLE IF NOT EXISTS turns ("
    "task_id TEXT NOT NULL, seq INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, "
    "PRIMARY KEY (task_id, seq))",
    "CREATE TABLE IF NOT EXISTS store_meta ("
    "key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)
STORE_VERSION = "2"


class StoreError(Exception):
    pass


class TaskStore:
    def __init__(self, path: str | Path | None):
        self.path = None if path is None else Path(path)
        self.error = ""
        self._memory: dict[str, str] | None = {} if path is None else None
        self._lock = threading.Lock()
        # 测试和监控用：真正写入 events 表的次数（插入或内容有变的更新）
        self.event_write_count = 0
        self.event_delete_all_count = 0
        self._persisted_events: dict[str, dict[int, str]] = {}
        self._persisted_turns: dict[str, dict[int, tuple[str, str]]] = {}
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
        if self.path is not None and records:
            try:
                with self._session() as conn:
                    self._ensure(conn)
                    for record in records:
                        _overlay_parts(conn, record)
                        self._remember_persisted(conn, str(record.get("id") or ""))
            except sqlite3.DatabaseError:
                self.error = _corrupt_message(self.path)
            except OSError as exc:
                self.error = f"任务记录读不了：{exc}。看看程序旁边的文件夹有没有读取权限。"
        if bad and not self.error:
            self.error = "有一条任务记录读不了，其余的还在。已经写在工作区里的文件不受影响。"
        records.sort(key=lambda item: str(item.get("created_at") or ""))
        return records

    def _probe(self) -> None:
        try:
            with self._session() as conn:
                self._ensure(conn)
        except sqlite3.DatabaseError:
            self.error = _corrupt_message(self.path)
        except OSError as exc:
            self.error = f"任务记录读不了：{exc}。看看程序旁边的文件夹有没有写入权限。"

    def _write(self, task_id: str, created_at: str, payload: str) -> None:
        try:
            if self.path is None:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._session() as conn:
                self._ensure(conn)
                # 任务主记录仍更新；事件和对话只同步有变化的行
                slim = _slim_payload(payload)
                conn.execute(
                    "INSERT INTO tasks (id, created_at, payload) VALUES (?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET created_at = excluded.created_at, payload = excluded.payload",
                    (task_id, created_at, slim),
                )
                _sync_parts(self, conn, task_id, payload)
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
            with self._session() as conn:
                rows = conn.execute("SELECT payload FROM tasks ORDER BY created_at ASC, rowid ASC").fetchall()
        except sqlite3.DatabaseError:
            self.error = _corrupt_message(self.path)
            return []
        except OSError as exc:
            self.error = f"任务记录读不了：{exc}。看看程序旁边的文件夹有没有读取权限。"
            return []
        return [row[0] for row in rows if row and isinstance(row[0], str)]

    def _ensure(self, conn: sqlite3.Connection) -> None:
        for statement in _SCHEMA:
            conn.execute(statement)
        row = conn.execute("SELECT value FROM store_meta WHERE key = 'version'").fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO store_meta (key, value) VALUES ('version', ?)",
                (STORE_VERSION,),
            )
        elif str(row[0]) != STORE_VERSION:
            conn.execute(
                "UPDATE store_meta SET value = ? WHERE key = 'version'",
                (STORE_VERSION,),
            )

    def _remember_persisted(self, conn: sqlite3.Connection, task_id: str) -> None:
        if not task_id:
            return
        events = {
            int(seq): str(payload)
            for seq, payload in conn.execute(
                "SELECT seq, payload FROM events WHERE task_id = ?",
                (task_id,),
            )
        }
        turns = {
            int(seq): (str(role), str(content))
            for seq, role, content in conn.execute(
                "SELECT seq, role, content FROM turns WHERE task_id = ?",
                (task_id,),
            )
        }
        self._persisted_events[task_id] = events
        self._persisted_turns[task_id] = turns

    def _connect(self) -> sqlite3.Connection:
        if self.path is None:
            raise StoreError("任务记录没有放到文件里。")
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def _session(self):
        """提交并关掉连接。sqlite 的 with 只提交，不关闭，Windows 上会占着临时文件。"""
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _corrupt_message(path: Path | None) -> str:
    name = path.name if path is not None else STORE_NAME
    where = str(path) if path is not None else name
    return (
        f"任务记录读不了：{name} 不是能用的记录文件。文件在 {where}。"
        "可以把它移走，重新打开后会重新记录。已经写在工作区里的文件还在。"
    )


def _slim_payload(payload: str) -> str:
    """主表里不重复塞完整事件列表，事件以 events 表为准；旧库仍可读。"""
    try:
        record = json.loads(payload)
    except json.JSONDecodeError:
        return payload
    if not isinstance(record, dict):
        return payload
    slim = dict(record)
    # 保留条数提示，完整内容在 events / turns
    events = slim.get("events") if isinstance(slim.get("events"), list) else []
    slim["events"] = []
    slim["event_count"] = len(events)
    return json.dumps(slim, ensure_ascii=False)


def _sync_parts(store: TaskStore, conn: sqlite3.Connection, task_id: str, payload: str) -> None:
    try:
        record = json.loads(payload)
    except json.JSONDecodeError:
        return
    if not isinstance(record, dict):
        return
    events = record.get("events") if isinstance(record.get("events"), list) else []
    known = store._persisted_events.setdefault(task_id, {})
    seen: set[int] = set()
    for index, event in enumerate(events, start=1):
        if not isinstance(event, dict):
            continue
        try:
            seq = int(event.get("id") or index)
        except (TypeError, ValueError):
            seq = index
        seen.add(seq)
        blob = json.dumps(event, ensure_ascii=False)
        kind = str(event.get("kind") or "")
        previous = known.get(seq)
        if previous == blob:
            continue
        conn.execute(
            "INSERT INTO events (task_id, seq, kind, payload) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(task_id, seq) DO UPDATE SET kind = excluded.kind, payload = excluded.payload",
            (task_id, seq, kind, blob),
        )
        known[seq] = blob
        store.event_write_count += 1

    # 对话按事件顺序追加/更新，不再整表删除
    turns_known = store._persisted_turns.setdefault(task_id, {})
    for index, event in enumerate(events, start=1):
        if not isinstance(event, dict):
            continue
        kind = str(event.get("kind") or "")
        if kind not in {"user", "assistant"}:
            continue
        content = str(event.get("content") or "")
        if not content:
            continue
        try:
            seq = int(event.get("id") or index)
        except (TypeError, ValueError):
            seq = index
        role = "user" if kind == "user" else "assistant"
        previous = turns_known.get(seq)
        if previous == (role, content):
            continue
        conn.execute(
            "INSERT INTO turns (task_id, seq, role, content) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(task_id, seq) DO UPDATE SET role = excluded.role, content = excluded.content",
            (task_id, seq, role, content),
        )
        turns_known[seq] = (role, content)


def _overlay_parts(conn: sqlite3.Connection, record: dict) -> None:
    task_id = str(record.get("id") or "")
    if not task_id:
        return
    try:
        event_rows = conn.execute(
            "SELECT payload FROM events WHERE task_id = ? ORDER BY seq ASC",
            (task_id,),
        ).fetchall()
        turn_rows = conn.execute(
            "SELECT role, content FROM turns WHERE task_id = ? ORDER BY seq ASC",
            (task_id,),
        ).fetchall()
    except sqlite3.DatabaseError:
        return
    if event_rows:
        events = []
        for row in event_rows:
            try:
                event = json.loads(row[0])
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                events.append(event)
        if events:
            record["events"] = events
    elif not isinstance(record.get("events"), list):
        record["events"] = []
    if turn_rows:
        conversation = [{"role": str(role), "content": str(content)} for role, content in turn_rows]
        record["conversation"] = conversation
        users = [item["content"] for item in conversation if item["role"] == "user" and item["content"]]
        if users:
            record["user_texts"] = users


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
