"""工作区文件夹放在哪。

可以同时记下几个有名字的文件夹，当前用哪一个也写在 workspace_setting.json。
助手仍然只能读写当前这一个文件夹里的相对路径。
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import uuid
from pathlib import Path

SETTINGS_NAME = "workspace_setting.json"


class WorkspaceError(Exception):
    pass


class WorkspaceState:
    """进程里当前生效的工作区。任务拿着这个对象，改路径之后新的读写能看见。"""

    def __init__(self, path: Path):
        self._path = Path(path)
        self._lock = threading.Lock()

    def get(self) -> Path:
        with self._lock:
            return self._path

    def set(self, path: Path) -> None:
        with self._lock:
            self._path = Path(path)


def install_dir() -> Path:
    """程序所在目录。打成 exe 之后是 exe 旁边，不是解压临时目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def bundle_dir() -> Path:
    """模板、静态文件和示例材料所在目录。"""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return install_dir()


def default_workspace(base: Path | None = None) -> Path:
    root = base or install_dir()
    configured = os.environ.get("WORKSPACE_DIR", "workspace").strip() or "workspace"
    location = Path(os.path.expanduser(configured))
    if not location.is_absolute():
        location = root / location
    return location.resolve(strict=False)


def parse_workspace_path(raw: str, base: Path) -> Path:
    text = (raw or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        text = text[1:-1].strip()
    if not text:
        raise WorkspaceError("请填写工作区文件夹的路径。")
    if "\x00" in text or any(ord(char) < 32 for char in text):
        raise WorkspaceError("路径里有不能使用的字符。")
    text = os.path.expandvars(os.path.expanduser(text))
    unified = text.replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", unified) and os.name != "nt":
        raise WorkspaceError("这是 Windows 盘符路径。这台电脑不是 Windows，用不了这个路径。")
    path = Path(text) if os.name == "nt" else Path(unified)
    if not path.is_absolute():
        path = base / path
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise WorkspaceError(f"这个路径无法解析：{exc}") from exc


def path_contains_app(candidate: Path, install: Path) -> bool:
    install_path = install.resolve(strict=False)
    folder = candidate.resolve(strict=False)
    return folder == install_path or install_path.is_relative_to(folder)


def prepare_workspace(path: Path, install: Path) -> Path:
    folder = Path(path).resolve(strict=False)
    if path_contains_app(folder, install):
        raise WorkspaceError("这个文件夹套着程序本身。请换一个单独的文件夹，例如项目里的 workspace。")
    if folder.exists() and not folder.is_dir():
        raise WorkspaceError("这个路径是文件，不是文件夹。")
    created = False
    if not folder.exists():
        parent = folder.parent
        if not parent.is_dir():
            raise WorkspaceError("上一级文件夹不存在，没有创建，也没有改工作区。")
        try:
            folder.mkdir(parents=False, exist_ok=True)
            created = True
        except OSError as exc:
            raise WorkspaceError(f"建不了这个文件夹：{exc}") from exc
    probe = folder / f".workspace-write-test-{os.getpid()}"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        if created:
            try:
                folder.rmdir()
            except OSError:
                pass
        raise WorkspaceError("这个文件夹不能写入，没有改工作区。") from exc
    return folder


def read_setting(path: Path) -> tuple[str | None, str | None]:
    """返回 (保存的路径, 错误说明)。没有这个文件时两个都是 None。"""
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, "工作区设置文件读不了，已改用默认文件夹。"
    if not isinstance(data, dict):
        return None, "工作区设置文件读不了，已改用默认文件夹。"
    saved = data.get("path")
    if saved is None or saved == "":
        return None, None
    if not isinstance(saved, str):
        return None, "工作区设置文件读不了，已改用默认文件夹。"
    return saved, None


def write_setting(path: Path, folder: Path) -> None:
    payload = json.dumps({"path": str(folder)}, ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(payload, encoding="utf-8", newline="\n")
    temporary.replace(path)


def clear_setting(path: Path | None) -> None:
    if path is None or not path.is_file():
        return
    try:
        path.unlink()
    except OSError as exc:
        raise WorkspaceError(f"没能清掉已保存的路径：{exc}") from exc


class WorkspaceBook:
    """页面上的工作区列表。path 字段始终是当前正在用的那一个。"""

    def __init__(self, entries: list[dict], active_id: str):
        self.entries = entries
        self.active_id = active_id
        self.active()

    @classmethod
    def single(cls, folder: Path, name: str) -> "WorkspaceBook":
        entry = {"id": _new_id(), "name": name, "path": str(folder)}
        return cls([entry], entry["id"])

    def active(self) -> dict:
        for entry in self.entries:
            if entry["id"] == self.active_id:
                return entry
        self.active_id = self.entries[0]["id"]
        return self.entries[0]

    def active_path(self) -> Path:
        return Path(self.active()["path"])

    def active_name(self) -> str:
        return str(self.active()["name"])

    def public(self) -> list[dict]:
        current = self.active_id
        return [
            {
                "id": entry["id"],
                "name": entry["name"],
                "path": entry["path"],
                "active": entry["id"] == current,
            }
            for entry in self.entries
        ]

    def snapshot(self) -> tuple[list[dict], str]:
        return [dict(entry) for entry in self.entries], self.active_id

    def restore(self, entries: list[dict], active_id: str) -> None:
        self.entries = entries
        self.active_id = active_id

    def activate_folder(self, folder: Path, name: str | None = None) -> None:
        folder = Path(folder)
        for entry in self.entries:
            if Path(entry["path"]) == folder:
                self.active_id = entry["id"]
                return
        chosen = _unique_name(name or folder.name or "工作区", self.entries)
        entry = {"id": _new_id(), "name": chosen, "path": str(folder)}
        self.entries.append(entry)
        self.active_id = entry["id"]

    def add(self, folder: Path, name: str) -> dict:
        folder = Path(folder)
        for entry in self.entries:
            if Path(entry["path"]) == folder:
                raise WorkspaceError("这个文件夹已经在列表里。直接改用它就行。")
        clean = _clean_name(name)
        if any(entry["name"] == clean for entry in self.entries):
            raise WorkspaceError("已经有同名的工作区。")
        entry = {"id": _new_id(), "name": clean, "path": str(folder)}
        self.entries.append(entry)
        self.active_id = entry["id"]
        return entry

    def switch(self, entry_id: str) -> Path:
        for entry in self.entries:
            if entry["id"] == entry_id:
                self.active_id = entry_id
                return Path(entry["path"])
        raise WorkspaceError("没有这个工作区。")

    def remove(self, entry_id: str) -> None:
        if len(self.entries) <= 1:
            raise WorkspaceError("至少留一个工作区。文件夹里的文件不会删。")
        kept = [entry for entry in self.entries if entry["id"] != entry_id]
        if len(kept) == len(self.entries):
            raise WorkspaceError("没有这个工作区。")
        self.entries = kept
        if self.active_id == entry_id:
            self.active_id = self.entries[0]["id"]

    def rename(self, entry_id: str, name: str) -> None:
        clean = _clean_name(name)
        for entry in self.entries:
            if entry["id"] != entry_id and entry["name"] == clean:
                raise WorkspaceError("已经有同名的工作区。")
        for entry in self.entries:
            if entry["id"] == entry_id:
                entry["name"] = clean
                return
        raise WorkspaceError("没有这个工作区。")

    def reset_default(self, folder: Path) -> None:
        entry = {"id": _new_id(), "name": "默认", "path": str(folder)}
        self.entries = [entry]
        self.active_id = entry["id"]

    def to_json(self) -> dict:
        current = self.active()
        return {
            "path": current["path"],
            "active_id": self.active_id,
            "workspaces": [dict(entry) for entry in self.entries],
        }


def load_book(path: Path | None, active: Path, default: Path, install: Path) -> tuple[WorkspaceBook, str]:
    """读列表。旧文件里只有 path 时，当成一个工作区。用不了的项会拿掉并说明原因。"""
    active = Path(active)
    fallback = WorkspaceBook.single(active, _auto_name(active, default))
    if path is None or not path.is_file():
        return fallback, ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return fallback, ""
    raw_entries = data.get("workspaces") if isinstance(data, dict) else None
    if not isinstance(raw_entries, list) or not raw_entries:
        return fallback, ""
    entries: list[dict] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        raw_path = item.get("path")
        raw_name = item.get("name")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        try:
            folder = prepare_workspace(parse_workspace_path(raw_path, install), install)
        except WorkspaceError as exc:
            label = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else raw_path
            skipped.append(f"{label}：{exc}")
            continue
        key = str(folder)
        if key in seen:
            continue
        seen.add(key)
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else _auto_name(folder, default)
        if len(name) > 32:
            name = name[:32]
        name = _unique_name(name, entries)
        entry_id = item.get("id")
        if not isinstance(entry_id, str) or not entry_id.strip():
            entry_id = _new_id()
        entries.append({"id": entry_id, "name": name, "path": key})
    if str(active) not in seen:
        try:
            folder = prepare_workspace(active, install)
        except WorkspaceError:
            folder = active
        entries.append({
            "id": _new_id(),
            "name": _unique_name(_auto_name(folder, default), entries),
            "path": str(folder),
        })
    if not entries:
        return fallback, _skip_warning(skipped)
    active_id = ""
    for entry in entries:
        if Path(entry["path"]) == active:
            active_id = entry["id"]
            break
    if not active_id:
        active_id = entries[0]["id"]
    return WorkspaceBook(entries, active_id), _skip_warning(skipped)


def write_book(path: Path, book: WorkspaceBook) -> None:
    payload = json.dumps(book.to_json(), ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(payload, encoding="utf-8", newline="\n")
    temporary.replace(path)


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _clean_name(name: str) -> str:
    text = (name or "").strip()
    if not text:
        raise WorkspaceError("先给工作区起个名字。")
    if len(text) > 32:
        raise WorkspaceError("名字请控制在 32 个字以内。")
    if "\x00" in text or any(ord(char) < 32 for char in text):
        raise WorkspaceError("名字里有不能使用的字符。")
    return text


def _unique_name(name: str, entries: list[dict]) -> str:
    taken = {entry["name"] for entry in entries}
    if name not in taken:
        return name
    for index in range(2, 100):
        candidate = f"{name} {index}"
        if candidate not in taken:
            return candidate
    return name + " " + _new_id()[:4]


def _auto_name(folder: Path, default: Path | None = None) -> str:
    if default is not None and Path(folder) == Path(default):
        return "默认"
    text = Path(folder).name.strip() or "工作区"
    return text[:32]


def _skip_warning(skipped: list[str]) -> str:
    if not skipped:
        return ""
    if len(skipped) == 1:
        return f"有一个工作区现在用不了，已从列表里拿掉。{skipped[0]}"
    return f"有 {len(skipped)} 个工作区现在用不了，已从列表里拿掉。{skipped[0]}"


def seed_example(workspace: Path, bundle: Path) -> None:
    source = bundle / "workspace" / "示例-会议记录.txt"
    dest = workspace / "示例-会议记录.txt"
    if not source.is_file() or dest.exists():
        return
    try:
        dest.write_bytes(source.read_bytes())
    except OSError:
        return
