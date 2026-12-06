"""工作区文件夹放在哪。

默认是程序旁边的 workspace。页面上改过之后，写到 workspace_setting.json，
下次启动还用那一个。助手仍然只能读写这个文件夹里的相对路径。
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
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


def seed_example(workspace: Path, bundle: Path) -> None:
    source = bundle / "workspace" / "示例-会议记录.txt"
    dest = workspace / "示例-会议记录.txt"
    if not source.is_file() or dest.exists():
        return
    try:
        dest.write_bytes(source.read_bytes())
    except OSError:
        return
