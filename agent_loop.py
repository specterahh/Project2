"""自己写的工具循环。

先按 OpenAI 兼容接口发送 tools，读响应里的 tool_calls。
New API 后面的 deepseek-flash 和 glm-4 有时不回 tool_calls，或者直接拒绝 tools 字段。
这时改从正文里认一个 JSON：{"tool":"...", "arguments":{...}}，结束则是 {"final":"..."}。
"""

from __future__ import annotations

import copy
import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import office_files
import tools
from openai import APIConnectionError, APIStatusError, AuthenticationError, OpenAI
from tool_registry import registry

log = logging.getLogger("workbuddy")

MODELS = ("deepseek-flash", "glm-4")
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_BASE_URL = "http://127.0.0.1:3000/v1"
MAX_ROUNDS = 12
MAX_PLAN_STEPS = 8
MAX_TOOL_TRIES = 3
MAX_PROMPT_CHARS = 28_000

SYSTEM_PROMPT = """你是办公助手。用户交来一件工作，你把它做完，并留下可以打开的文件。不要闲聊。

做法：
1. 先调用 set_plan，把任务拆成 2 到 8 条短步骤。每条对应一次读取、整理或写入，按顺序做完，中间不要停下来问用户。
2. 需要材料时用 list_files、read_file。可以读文本、Word（.docx）、Excel（.xlsx）和 PDF。办公文件读到的是提取出的文字，不是原排版。只能读授权工作区里的文件。
3. 只有用户在任务里给出了 http(s) 链接，或该链接在允许名单里，才可以 fetch_url。不要搜索，不要顺着页面继续抓别的链接。
4. 交付物用 write_file。路径用相对路径。可以是 Markdown（如 会议纪要.md）、Word（.docx）、Excel（.xlsx）或 PDF（.pdf）。
   - Word 和 PDF 把正文写在 content 里，用 # 标题和 - 列表。
   - Excel 用 sheets：[{"name":"表名","rows":[["列","列"],["值","值"]]}]。不要写公式。
   工作区文件夹由用户在页面上设定。你只写相对路径，不要尝试修改工作区位置。系统会先请用户确认，确认前不要说文件已经保存。
5. 写完后用两三句话说明写了什么、文件叫什么。说明里不要重复贴出全文。

6. 涉及制度、材料、规定或用户说「按知识库」时，先调用 search_knowledge 检索。有结果就依据片段作答，并写明文档名，引用原句或原片段。没有结果时必须明确写「未找到相关资料」，不要编造文档名或引用。

限制：
- 不要编造引用、数字和文件内容。读不到就说读不到。知识库没有依据时写「未找到相关资料」。
- 不要让用户替你执行命令。

如果接口不能使用函数调用，每次只输出一个 JSON 对象，不要加别的字：
{"tool":"工具名","arguments":{}}
没有工具要调用时，输出：
{"final":"给用户的说明"}
"""

KNOWN_TOOLS = {"set_plan", "list_files", "read_file", "fetch_url", "write_file", "search_knowledge"}

TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "set_plan",
            "description": "公布当前任务的步骤。动手前先调用，步骤变了再调用一次。",
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "按顺序的中文短句，2 到 8 条，每条一件具体的事",
                    }
                },
                "required": ["steps"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出授权工作区中的文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "subdir": {"type": "string", "description": "工作区内的子目录，可空"}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取授权工作区里的文件。支持文本、Word、Excel 和 PDF。办公文件返回提取出的文字。",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "相对路径"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "打开用户给出的或允许名单内的一条公开 http(s) 链接，取出正文供引用。",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "在知识库里检索与问题相关的文档片段。回答依据制度或已入库材料前先调用。返回文档名和引用片段；没有结果时会写明未找到相关资料。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要检索的问题或关键词"}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "请求把文件写入工作区。支持 .md、.txt、.docx、.xlsx、.pdf。真正落盘前会请用户确认，覆盖也要确认。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对路径，例如 会议纪要.md、说明.docx、清单.xlsx、纪要.pdf"},
                    "content": {"type": "string", "description": "Markdown 或 PDF、Word 的正文。写 xlsx 时可以改用 sheets"},
                    "sheets": {
                        "type": "array",
                        "description": "写 xlsx 时使用。每项含 name 和 rows（二维数组）",
                        "items": {"type": "object"},
                    },
                    "also_docx": {
                        "type": "boolean",
                        "description": "为 true 时，给 Markdown 同时导出同名 docx，仍需用户确认",
                    },
                },
                "required": ["path"],
            },
        },
    },
]


class ConfigError(Exception):
    pass


@dataclass
class Call:
    id: str
    name: str
    arguments: dict
    native: bool


class Task:
    def __init__(
        self,
        text: str,
        model: str,
        base_url: str,
        api_key: str,
        workspace,
        allowlist: str,
        model_timeout: float = 90,
        temperature: float = 0.2,
        workspace_name: str = "",
        on_change=None,
    ):
        self.id = uuid.uuid4().hex
        self.text = text
        first = text.strip().splitlines()[0]
        self.title = first if len(first) <= 32 else first[:32] + "…"
        self.model = model
        self.base_url = base_url
        self.api_key = api_key
        self.temperature = temperature
        self._workspace = workspace
        self.deliverable_roots: dict[str, Path] = {}
        self.allowlist = allowlist
        self.model_timeout = model_timeout
        self.status = "running"
        self.phase = "planning"
        self.plan: list[str] = []
        self.plan_index = 0
        self.events: list[dict] = []
        self.user_texts = [text]
        self.messages: list[dict] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": text},
        ]
        self.pending: dict | None = None
        self.confirm_event = threading.Event()
        self.confirm_result: dict | None = None
        self.deliverables: list[str] = []
        self.error: dict | None = None
        self.created_at = time.strftime("%Y-%m-%d %H:%M:%S")
        self.lock = threading.Lock()
        self.tools_rejected = False
        self.turns = 0
        self.thread: threading.Thread | None = None
        self.inflight = False
        self.cancel_requested = False
        self.write_attempted = False
        self.writing = False
        self._seq = 0
        self.on_change = on_change
        self.history_error = ""
        self.workspace_name = workspace_name
        self._offer_blob: bytes | None = None
        self._offer_extra: dict[str, bytes] = {}
        self.agent_id = "executor"
        self.platform = None
        self.knowledge = None
        try:
            self.workspace_path = str(self.workspace)
        except Exception:
            self.workspace_path = ""
        self.add_event("user", content=text)

    @classmethod
    def from_record(cls, record: dict, workspace, on_change=None) -> "Task":
        task = cls.__new__(cls)
        text = str(record.get("text") or "")
        task.id = str(record.get("id") or uuid.uuid4().hex)
        task.text = text
        task.title = str(record.get("title") or "任务")
        task.model = str(record.get("model") or DEFAULT_MODEL)
        task.base_url = str(record.get("base_url") or DEFAULT_BASE_URL)
        task.api_key = ""
        try:
            task.temperature = float(record.get("temperature") if record.get("temperature") is not None else 0.2)
        except (TypeError, ValueError):
            task.temperature = 0.2
        task._workspace = workspace
        roots = record.get("deliverable_roots") if isinstance(record.get("deliverable_roots"), dict) else {}
        task.deliverable_roots = {str(key): Path(value) for key, value in roots.items()}
        task.allowlist = str(record.get("allowlist") or "")
        try:
            task.model_timeout = float(record.get("model_timeout") or 90)
        except (TypeError, ValueError):
            task.model_timeout = 90
        task.status = str(record.get("status") or "answered")
        task.phase = str(record.get("phase") or "delivering")
        task.plan = [str(item) for item in (record.get("plan") or []) if str(item).strip()]
        try:
            task.plan_index = int(record.get("plan_index") or 0)
        except (TypeError, ValueError):
            task.plan_index = 0
        task.events = [item for item in record.get("events") or [] if isinstance(item, dict)]
        user_texts = record.get("user_texts")
        task.user_texts = [str(item) for item in user_texts] if isinstance(user_texts, list) and user_texts else ([text] if text else [])
        messages = record.get("messages")
        if not isinstance(messages, list) or not messages:
            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ]
        task.messages = messages
        task.pending = None
        task.confirm_event = threading.Event()
        task.confirm_result = None
        task.deliverables = [str(item) for item in record.get("deliverables") or []]
        task.error = record.get("error") if isinstance(record.get("error"), dict) else None
        task.created_at = str(record.get("created_at") or "")
        task.lock = threading.Lock()
        task.tools_rejected = bool(record.get("tools_rejected"))
        try:
            task.turns = int(record.get("turns") or 0)
        except (TypeError, ValueError):
            task.turns = 0
        task.thread = None
        task.inflight = False
        task.cancel_requested = False
        task.write_attempted = bool(record.get("write_attempted"))
        task.writing = False
        try:
            task._seq = int(record.get("seq") or len(task.events))
        except (TypeError, ValueError):
            task._seq = len(task.events)
        task.on_change = on_change
        task.history_error = ""
        task.workspace_name = str(record.get("workspace_name") or "")
        task.workspace_path = str(record.get("workspace_path") or "")
        task._offer_blob = None
        task._offer_extra = {}
        task.agent_id = str(record.get("agent_id") or "executor")
        task.platform = None
        task.knowledge = None
        return task

    @property
    def workspace(self) -> Path:
        value = self._workspace
        if isinstance(value, Path):
            return value
        getter = getattr(value, "get", None)
        if callable(getter):
            return Path(getter())
        return Path(value)

    def add_user(self, text: str) -> None:
        self.user_texts.append(text)
        self.messages.append({"role": "user", "content": text})
        self.add_event("user", content=text)

    def add_event(self, kind: str, **fields) -> dict:
        with self.lock:
            self._seq += 1
            event = {"id": self._seq, "kind": kind, "at": time.strftime("%H:%M:%S"), **fields}
            self.events.append(event)
        self._changed()
        return event

    def set_phase(self, phase: str) -> None:
        with self.lock:
            if self.phase == phase:
                self._sync_plan_locked()
                return
            self.phase = phase
            self._sync_plan_locked()
        self.add_event("phase", phase=phase)

    def _sync_plan_locked(self) -> None:
        count = len(self.plan)
        if count == 0:
            self.plan_index = 0
            return
        if self.phase == "delivering" or self.status == "delivered":
            self.plan_index = count - 1
        elif self.phase == "acting":
            self.plan_index = min(count - 1, 1)
        else:
            self.plan_index = 0

    def _changed(self) -> None:
        callback = getattr(self, "on_change", None)
        if callback is None:
            return
        try:
            callback(self)
        except Exception as exc:
            self.history_error = str(exc)

    def to_record(self) -> dict:
        with self.lock:
            return {
                "id": self.id,
                "title": self.title,
                "text": self.text,
                "model": self.model,
                "base_url": self.base_url,
                "temperature": self.temperature,
                "status": self.status,
                "phase": self.phase,
                "plan": list(self.plan),
                "plan_index": self.plan_index,
                "events": copy.deepcopy(self.events),
                "messages": copy.deepcopy(self.messages),
                "user_texts": list(self.user_texts),
                "deliverables": list(self.deliverables),
                "deliverable_roots": {key: str(value) for key, value in self.deliverable_roots.items()},
                "error": copy.deepcopy(self.error) if self.error else None,
                "turns": self.turns,
                "created_at": self.created_at,
                "write_attempted": self.write_attempted,
                "tools_rejected": self.tools_rejected,
                "seq": self._seq,
                "workspace_path": self.workspace_path,
                "workspace_name": self.workspace_name,
                "allowlist": self.allowlist,
                "model_timeout": self.model_timeout,
                "agent_id": getattr(self, "agent_id", "executor") or "executor",
            }

    def to_public(self) -> dict:
        with self.lock:
            deliverables = list(self.deliverables)
            pending = _public_pending(self.pending)
            events = [dict(item) for item in self.events]
            plan = list(self.plan)
            error = dict(self.error) if self.error else None
            roots = dict(self.deliverable_roots)
            snapshot = {
                "id": self.id,
                "title": self.title,
                "model": self.model,
                "status": self.status,
                "status_label": status_label(self.status, self.phase),
                "phase": self.phase,
                "plan": plan,
                "plan_index": self.plan_index,
                "events": events,
                "pending_write": pending,
                "error": error,
                "turns": self.turns,
                "inflight": self.inflight,
                "created_at": self.created_at,
                "workspace_name": self.workspace_name,
                "workspace_path": self.workspace_path,
                "history_error": self.history_error,
                "agent_id": getattr(self, "agent_id", "executor") or "executor",
            }
        fallback = self.workspace
        files = []
        for rel in deliverables:
            path = Path(roots.get(rel, fallback)) / rel
            files.append({"name": rel, "size": path.stat().st_size if path.is_file() else 0})
        snapshot["deliverables"] = files
        snapshot["preview"] = _preview(roots, deliverables, fallback)
        return snapshot

    def summary(self) -> dict:
        with self.lock:
            return {
                "id": self.id,
                "title": self.title,
                "model": self.model,
                "status": self.status,
                "status_label": status_label(self.status, self.phase),
                "phase": self.phase,
                "created_at": self.created_at,
                "turns": self.turns,
                "inflight": self.inflight,
                "workspace_name": self.workspace_name,
                "workspace_path": self.workspace_path,
                "artifacts": list(self.deliverables),
            }


def _public_pending(pending: dict | None) -> dict | None:
    if not pending:
        return None
    shown = dict(pending)
    shown.pop("content_bytes", None)
    return shown


def status_label(status: str, phase: str) -> str:
    if status == "awaiting_confirmation":
        return "等待你确认写入"
    if status == "cancelled":
        return "已取消"
    if status == "interrupted":
        return "上次没跑完"
    if status == "error":
        return "出错了"
    if status == "delivered":
        return "已交付"
    if status == "answered":
        return "已回答"
    if status == "no_file":
        return "未生成文件"
    if phase == "acting":
        return "正在执行"
    if phase == "delivering":
        return "正在整理交付"
    return "正在规划"


def _preview(roots: dict, deliverables: list[str], fallback: Path) -> dict | None:
    for rel in reversed(deliverables):
        found = _preview_one(roots, rel, fallback)
        if found is not None:
            return found
    return None


def _preview_one(roots: dict, rel: str, fallback: Path) -> dict | None:
    path = Path(roots.get(rel, fallback)) / rel
    if not path.is_file():
        return None
    suffix = path.suffix.lower()
    if suffix in office_files.OFFICE_SUFFIXES:
        try:
            described = office_files.describe_file(path)
        except office_files.OfficeError as exc:
            return {
                "name": rel,
                "content": "",
                "format": suffix.lstrip("."),
                "format_label": office_files.LABELS.get(suffix, "文件"),
                "note": str(exc),
                "blocks": [],
            }
        described["name"] = rel
        return described
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if len(text) > 20_000:
        text = text[:20_000] + "\n…"
    kind = "markdown" if suffix == ".md" else "text"
    label = "Markdown" if suffix == ".md" else "文本"
    return {"name": rel, "content": text, "format": kind, "format_label": label, "blocks": []}


def normalize_base_url(url: str) -> str:
    value = (url or "").strip().rstrip("/")
    if not value:
        value = DEFAULT_BASE_URL
    if not (value.startswith("http://") or value.startswith("https://")):
        raise ConfigError("网关地址要以 http:// 或 https:// 开头。")
    from urllib.parse import urlsplit

    path = urlsplit(value).path.rstrip("/")
    if path == "":
        value += "/v1"
    return value


def resolve_key(provided: str, environ_key: str) -> str:
    key = (provided or "").strip() or (environ_key or "").strip()
    if not key:
        raise ConfigError("先填写 sk- 密钥，或在环境变量 NEWAPI_API_KEY 里配置。密钥不要写进仓库。")
    if not key.startswith("sk-"):
        raise ConfigError("这把密钥不是 sk- 开头。请用 New API 管理页发出来的密钥。")
    return key


def resolve_model(name: str, allowed: tuple[str, ...] | None = None) -> str:
    choices = tuple(allowed) if allowed else MODELS
    chosen = (name or "").strip() or DEFAULT_MODEL
    if chosen not in choices:
        raise ConfigError(f"模型「{chosen}」还没配置。可选 deepseek-flash 或 glm-4，也可以在页面上添加。")
    return chosen


def _apply_platform_prompt(task: Task) -> None:
    """把已启用的技能和当前智能体说明追加进系统提示，不改原有工具循环。"""
    hub = getattr(task, "platform", None)
    if hub is None:
        return
    chunks = []
    agent_id = getattr(task, "agent_id", "") or "executor"
    try:
        agents = {a["id"]: a for a in hub._list_agents()}
    except Exception:
        return
    current = agents.get(agent_id)
    if current and current.get("system_hint"):
        chunks.append(f"当前智能体：{current.get('name') or agent_id}。{current['system_hint']}")
    try:
        for text in hub.enabled_skill_instructions():
            if text:
                chunks.append(text)
        catalog = hub.mcp_tool_catalog()
    except Exception:
        catalog = []
    if catalog:
        names = ", ".join(f"{item['server']}:{item['name']}" for item in catalog[:12])
        chunks.append(
            f"已接入的 MCP 工具（可在平台页试用）：{names}。真正读写文件仍用本助手自带工具，并遵守确认规则。"
        )
    kb = getattr(task, "knowledge", None)
    if kb is not None:
        try:
            count = len([d for d in kb.public().get("documents", []) if d.get("status") == "ready"])
        except Exception:
            count = 0
        if count:
            chunks.append(
                f"知识库里现有 {count} 份可用文档。涉及这些材料时先 search_knowledge；有片段就标注文档名并引用，没有就写未找到相关资料。"
            )
        else:
            chunks.append("知识库目前没有可用文档。若用户问知识库内容，说明还没有资料。")
    if not chunks:
        return
    extra = "\n".join(chunks)
    with task.lock:
        if task.messages and task.messages[0].get("role") == "system":
            base = str(task.messages[0].get("content") or "")
            marker = "【工作平台】"
            if marker in base:
                base = base.split(marker)[0].rstrip()
            task.messages[0]["content"] = f"{base}\n\n{marker}\n{extra}"


def run_task(task: Task, confirm_timeout: float = 600, client: OpenAI | None = None) -> None:
    try:
        with task.lock:
            task.inflight = True
        _run(task, confirm_timeout, client)
    except Exception as exc:
        with task.lock:
            cancelled = task.cancel_requested
        if cancelled:
            _mark_cancelled(task)
            return
        code, message, hint = classify_error(exc)
        secret = task.api_key
        if secret:
            message = message.replace(secret, "sk-…")
            hint = hint.replace(secret, "sk-…")
        task.error = {"code": code, "message": message, "hint": hint}
        with task.lock:
            if task.cancel_requested:
                task.status = "cancelled"
                task.pending = None
            else:
                task.status = "error"
        if not task.cancel_requested:
            task.add_event("error", code=code, message=message, hint=hint)
        log.error("task %s failed: %s", task.id, type(exc).__name__)
    finally:
        with task.lock:
            task.inflight = False
            task.writing = False
        task._changed()


def _run(task: Task, confirm_timeout: float, client: OpenAI | None) -> None:
    if _halt_if_cancelled(task):
        return
    _apply_platform_prompt(task)
    task.turns += 1
    task.set_phase("planning")
    with task.lock:
        run_model = task.model
        run_temperature = task.temperature
        run_base = task.base_url
        run_key = task.api_key
        try:
            task.workspace_path = str(task.workspace)
        except Exception:
            pass
    owned = client or OpenAI(
        base_url=run_base,
        api_key=run_key,
        timeout=task.model_timeout,
        max_retries=0,
    )
    for _round in range(MAX_ROUNDS):
        if _halt_if_cancelled(task):
            return
        message = _complete(owned, task, run_model, run_temperature)
        if _halt_if_cancelled(task):
            return
        calls, final_text = interpret(message)
        if not calls:
            task.set_phase("delivering")
            text = (final_text if final_text is not None else "") or ""
            text = text.strip() or "（模型没有留下说明）"
            task.messages.append({"role": "assistant", "content": text})
            task.add_event("assistant", content=text)
            _finish(task)
            return

        names = [call.name for call in calls]
        if "write_file" in names:
            task.set_phase("delivering")
        elif any(name != "set_plan" for name in names):
            task.set_phase("acting")

        if calls[0].native:
            task.messages.append(_assistant_native(message))
            for call in calls:
                if _halt_if_cancelled(task):
                    return
                result = _execute(task, call, confirm_timeout)
                task.messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
                if _halt_if_cancelled(task):
                    return
        else:
            task.messages.append({"role": "assistant", "content": message.content or ""})
            chunks = []
            for call in calls:
                if _halt_if_cancelled(task):
                    return
                result = _execute(task, call, confirm_timeout)
                chunks.append(f"工具 {call.name} 的结果：\n{result}")
                if _halt_if_cancelled(task):
                    return
            if chunks:
                task.messages.append({"role": "user", "content": "\n\n".join(chunks)})

    if _halt_if_cancelled(task):
        return
    task.error = {
        "code": "limit",
        "message": "这一轮步骤太多，先停下来。",
        "hint": "可以追问，让它从当前结果接着做；或者把任务拆小一点。",
    }
    with task.lock:
        if task.cancel_requested:
            task.status = "cancelled"
            task.pending = None
        else:
            task.status = "error"
    if not task.cancel_requested:
        task.add_event("error", **task.error)


def _halt_if_cancelled(task: Task) -> bool:
    with task.lock:
        if not task.cancel_requested:
            return False
        task.status = "cancelled"
        task.pending = None
    return True


def _mark_cancelled(task: Task) -> None:
    with task.lock:
        task.cancel_requested = True
        task.status = "cancelled"
        task.pending = None


def _finish(task: Task) -> None:
    """一轮结束时才定状态。有文件落盘才是已交付，不能因为模型回了话就当成交付。"""
    with task.lock:
        task.pending = None
        task._offer_blob = None
        task._offer_extra = {}
        if task.cancel_requested:
            task.status = "cancelled"
        elif task.deliverables:
            task.status = "delivered"
        elif task.write_attempted:
            task.status = "no_file"
        else:
            task.status = "answered"
    task._changed()


def _complete(client: OpenAI, task: Task, model_name: str | None = None, temperature: float | None = None):
    kwargs = {
        "model": model_name or task.model,
        "messages": _messages_for_model(task),
        "temperature": task.temperature if temperature is None else temperature,
        "max_tokens": 4096,
    }
    if not task.tools_rejected:
        kwargs["tools"] = registry.openai_tools()
        kwargs["tool_choice"] = "auto"
    try:
        response = client.chat.completions.create(**kwargs)
    except Exception as exc:
        if task.tools_rejected or not tools_were_rejected(exc):
            raise
        task.tools_rejected = True
        task.add_event("note", summary="这个模型没有接受函数调用，改为从正文里的 JSON 识别工具。")
        task.messages.append(
            {
                "role": "system",
                "content": "函数调用不可用。接下来每次只输出一个 JSON 对象："
                '{"tool":"工具名","arguments":{}} 或 {"final":"给用户的说明"}。不要输出别的文字。',
            }
        )
        kwargs.pop("tools", None)
        kwargs.pop("tool_choice", None)
        kwargs["messages"] = task.messages
        response = client.chat.completions.create(**kwargs)
    if not response.choices:
        raise RuntimeError("模型没有返回内容")
    return response.choices[0].message


def _execute(task: Task, call: Call, confirm_timeout: float) -> str:
    tries = MAX_TOOL_TRIES if registry.retries(call.name) else 1
    result = ""
    for attempt in range(tries):
        if attempt:
            task.add_event("note", summary="没成，再试一次。")
        try:
            result = _dispatch(task, call, confirm_timeout)
        except tools.ToolError as exc:
            _record_partial(task, exc.written)
            event = task.add_event("tool", name=call.name or "?", status="error", summary=str(exc))
            event["status"] = "error"
            result = str(exc)
        except Exception:
            log.error("tool %s crashed", call.name, exc_info=True)
            task.add_event("tool", name=call.name or "?", status="error", summary="工具执行失败")
            result = "工具执行失败。"
        if not _needs_retry(call.name, result):
            _mark_verified(task, call.name, result)
            return result
    task.add_event("note", summary="试了几次，停了。")
    return result


def _record_partial(task: Task, written: list[str], root: Path | None = None) -> None:
    if not written:
        return
    folder = root if root is not None else task.workspace
    with task.lock:
        for item in written:
            if item in task.deliverables:
                task.deliverables.remove(item)
            task.deliverables.append(item)
            task.deliverable_roots[item] = folder
    task._changed()


def _dispatch(task: Task, call: Call, confirm_timeout: float) -> str:
    handler = registry.handler(call.name)
    if handler is None:
        listed = "、".join(sorted(registry.names())) or "set_plan、list_files、read_file、fetch_url、write_file"
        task.add_event("tool", name=call.name or "?", status="error", summary="没有这个工具")
        return f"没有这个工具。可用的是 {listed}。"
    return handler(task, call.arguments or {}, confirm_timeout)


def _tool_plan(task: Task, args: dict, _confirm_timeout: float) -> str:
    return _set_plan(task, args.get("steps"))


def _tool_list(task: Task, args: dict, _confirm_timeout: float) -> str:
    event = task.add_event("tool", name="list_files", status="running", summary="正在查看工作区")
    try:
        listing = tools.list_files(task.workspace, str(args.get("subdir") or ""))
    except tools.ToolError as exc:
        event["status"] = "error"
        event["summary"] = str(exc)
        return str(exc)
    count = len([line for line in listing.splitlines() if line and not line.startswith("只列出")])
    event["status"] = "done"
    event["summary"] = "工作区是空的" if not listing else f"看到 {count} 个文件"
    return listing or "工作区里还没有文件。"


def _tool_read(task: Task, args: dict, _confirm_timeout: float) -> str:
    path = str(args.get("path") or "").strip()
    event = task.add_event("tool", name="read_file", status="running", summary=f"正在读取 {path or '文件'}")
    try:
        text = tools.read_file(task.workspace, path)
    except tools.ToolError as exc:
        event["status"] = "error"
        event["summary"] = str(exc)
        return str(exc)
    event["status"] = "done"
    event["summary"] = f"已读取 {path}"
    return text


def _tool_fetch(task: Task, args: dict, _confirm_timeout: float) -> str:
    url = str(args.get("url") or "").strip()
    event = task.add_event("tool", name="fetch_url", status="running", summary=f"正在打开 {url or '链接'}")
    try:
        body = tools.fetch_url(url, "\n".join(task.user_texts), task.allowlist)
    except tools.ToolError as exc:
        event["status"] = "error"
        event["summary"] = str(exc)
        return str(exc)
    event["status"] = "done"
    event["summary"] = f"已打开 {url}"
    return body



def _tool_search_knowledge(task: Task, args: dict, _confirm_timeout: float) -> str:
    kb = getattr(task, "knowledge", None)
    if kb is None:
        return "当前没有挂上知识库。"
    query = str(args.get("query") or "").strip()
    try:
        workspace = None
        try:
            workspace = task.workspace
        except Exception:
            workspace = None
        if workspace is not None:
            try:
                kb.sync_workspace_docs(workspace)
            except Exception:
                pass
        hits = kb.search(query)
    except Exception as exc:
        return f"知识库检索失败：{exc}"
    summary = kb.format_search_result(hits)
    # add_event 自己会拿 task.lock，这里不能外套一层普通 Lock，否则会死锁。
    task.add_event(
        "knowledge",
        summary=f"检索「{query}」→ {len(hits)} 条" if hits else f"检索「{query}」→ 未找到相关资料",
        query=query,
        hits=hits[:6],
    )
    return summary

def _tool_write(task: Task, args: dict, confirm_timeout: float) -> str:
    return _write(task, args, confirm_timeout)


def _set_plan(task: Task, steps) -> str:
    clean: list[str] = []
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, str) and step.strip():
                clean.append(step.strip())
            elif isinstance(step, dict) and str(step.get("title") or step.get("step") or "").strip():
                clean.append(str(step.get("title") or step.get("step")).strip())
    if not clean:
        task.add_event("tool", name="set_plan", status="error", summary="计划是空的")
        return "步骤是空的。请给出 2 到 8 条短句。"
    trimmed = False
    if len(clean) > MAX_PLAN_STEPS:
        clean = clean[:MAX_PLAN_STEPS]
        trimmed = True
    with task.lock:
        task.plan = clean
        task._sync_plan_locked()
    task.add_event("plan", steps=clean)
    task.add_event("tool", name="set_plan", status="done", summary=f"已列出 {len(clean)} 步")
    recorded = "已记录计划：" + "；".join(clean)
    if trimmed:
        recorded += "。先做前 8 步。"
    return recorded


def _normalize_newlines(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n")


def _write_manifest(workspace, rel: str, target: Path) -> list[dict]:
    suffix = target.suffix.lower()
    if suffix == ".docx":
        kind = "docx"
    elif suffix == ".xlsx":
        kind = "xlsx"
    elif suffix == ".pdf":
        kind = "pdf"
    else:
        kind = "text"
    files = [{
        "path": rel,
        "action": "overwrite" if target.exists() else "create",
        "kind": kind,
    }]
    if kind != "text":
        return files
    docx_rel = Path(rel).with_suffix(".docx").as_posix()
    try:
        docx_target = tools.resolve(workspace, docx_rel)
    except tools.ToolError:
        return files
    files.append({
        "path": docx_rel,
        "action": "overwrite" if docx_target.exists() else "create",
        "kind": "docx",
        "optional": True,
    })
    return files


def _write(task: Task, args: dict, confirm_timeout: float) -> str:
    task.write_attempted = True
    if _halt_if_cancelled(task):
        return "已取消，文件没有改动。"
    path = str(args.get("path") or "").strip()
    content = args.get("content")
    if not isinstance(content, str):
        content = "" if content is None else str(content)
    # 确认框里看到的就是稍后落盘的那一份。先定稿，保存时不再生成一版。
    # 文件夹也在这一刻定下来。确认之后就写到这个目录，即使设置又被改过。
    content = _normalize_newlines(content)
    root = task.workspace
    try:
        target = tools.resolve(root, path)
        rel = tools.relative(root, target)
    except tools.ToolError as exc:
        task.add_event("tool", name="write_file", status="error", summary=str(exc))
        return str(exc)

    suffix = target.suffix.lower()
    offer_blob: bytes | None = None
    offer_extra: dict[str, bytes] = {}
    blocks: list[dict] = []
    note = ""
    format_label = ""
    binary = suffix in office_files.OFFICE_SUFFIXES
    if binary:
        try:
            artifact = office_files.build(suffix, content, args.get("sheets"))
        except office_files.OfficeError as exc:
            task.add_event("tool", name="write_file", status="error", summary=str(exc))
            return str(exc)
        offer_blob = artifact.data
        shown = artifact.preview
        blocks = artifact.blocks
        note = artifact.note
        format_label = artifact.label
        files = _write_manifest(root, rel, target)
        suggest_docx = False
    else:
        if not content.strip():
            task.add_event("tool", name="write_file", status="error", summary="内容是空的，没有写入")
            return "内容是空的，没有写入。"
        if len(content) > 200_000:
            task.add_event("tool", name="write_file", status="error", summary="内容太长，没有写入")
            return "内容超过 20 万字，没有写入。"
        files = _write_manifest(root, rel, target)
        shown = content
        suggest_docx = suffix not in office_files.OFFICE_SUFFIXES and (
            bool(args.get("also_docx")) or rel.lower().endswith(".md")
        )
        if suggest_docx:
            docx_rel = next((item["path"] for item in files if item.get("optional")), "")
            if docx_rel:
                try:
                    offer_extra[docx_rel] = office_files.build_docx_bytes(content)
                except office_files.OfficeError as exc:
                    suggest_docx = False
                    files = [item for item in files if not item.get("optional")]
                    note = f"Word 这次没有一起准备：{exc}"

    overwrite = target.exists()
    created = [item["path"] for item in files if item["action"] == "create" and not item.get("optional")]
    covered = [item["path"] for item in files if item["action"] == "overwrite" and not item.get("optional")]
    summary = []
    if created:
        summary.append("将新建 " + "、".join(created))
    if covered:
        summary.append("将覆盖 " + "、".join(covered))
    event = task.add_event(
        "tool",
        name="write_file",
        status="awaiting_confirmation",
        summary="；".join(summary) or ("将覆盖 " if overwrite else "将新建 ") + rel,
    )
    pending = {
        "path": rel,
        "overwrite": overwrite,
        "content": shown,
        "preview": shown,
        "truncated": False,
        "chars": len(shown),
        "also_docx": suggest_docx,
        "files": files,
        "workspace": str(root),
        "binary": binary,
        "format": suffix.lstrip(".") if binary else ("markdown" if rel.lower().endswith(".md") else "text"),
        "format_label": format_label or ("Markdown" if rel.lower().endswith(".md") else "文本"),
        "blocks": blocks,
        "note": note,
        "bytes": len(offer_blob) if offer_blob is not None else len(shown.encode("utf-8")),
    }
    with task.lock:
        if task.cancel_requested:
            cancelled_early = True
            task._offer_blob = None
            task._offer_extra = {}
        else:
            task.confirm_event.clear()
            task.confirm_result = None
            task._offer_blob = offer_blob
            task._offer_extra = offer_extra
            task.pending = pending
            task.status = "awaiting_confirmation"
            cancelled_early = False
    task._changed()
    if cancelled_early:
        event["status"] = "cancelled"
        event["summary"] = "已取消，文件没有改动。"
        return "已取消，文件没有改动。"

    signaled = task.confirm_event.wait(confirm_timeout)
    decision_kind, saved_path, saved_content, also_docx, saved_root, saved_blob, saved_extra = _take_write_decision(task, signaled)
    if decision_kind != "write":
        if decision_kind == "cancelled":
            reason = "已取消，文件没有改动。"
            event["status"] = "cancelled"
        elif decision_kind == "timeout":
            reason = "等待确认超时，没有写入。"
            event["status"] = "rejected"
        else:
            reason = "用户拒绝了这次写入，文件没有改动。"
            event["status"] = "rejected"
        event["summary"] = reason
        return reason

    try:
        if isinstance(saved_blob, (bytes, bytearray)):
            written = [tools.write_bytes(saved_root, saved_path, bytes(saved_blob))]
        else:
            written = tools.write_file(saved_root, saved_path, saved_content, also_docx=False)
        if also_docx and saved_extra:
            for extra_rel, extra_data in saved_extra.items():
                try:
                    written.append(tools.write_bytes(saved_root, extra_rel, extra_data))
                except tools.ToolError as exc:
                    raise tools.ToolError(f"Markdown 已写入 {written[0]}。Word 没有生成：{exc}", written) from exc
    except tools.ToolError as exc:
        _record_partial(task, exc.written, saved_root)
        event["status"] = "error"
        event["summary"] = str(exc)
        return str(exc)
    finally:
        with task.lock:
            task.writing = False
    expected = _expected_bytes(written, saved_path, saved_content, saved_blob, saved_extra)
    if not _saved_matches(saved_root, written, expected):
        task.add_event("note", summary="文件没对上，再写一次。")
        try:
            if isinstance(saved_blob, (bytes, bytearray)):
                tools.write_bytes(saved_root, saved_path, bytes(saved_blob))
            else:
                tools.write_file(saved_root, saved_path, saved_content, also_docx=False)
            if also_docx and saved_extra:
                for extra_rel, extra_data in saved_extra.items():
                    tools.write_bytes(saved_root, extra_rel, extra_data)
        except tools.ToolError as exc:
            event["status"] = "error"
            event["verify"] = "fail"
            event["summary"] = str(exc)
            return str(exc)
    if not _saved_matches(saved_root, written, expected):
        event["status"] = "error"
        event["verify"] = "fail"
        event["summary"] = "文件没有写上。"
        return "文件没有写上。"
    _record_partial(task, written, saved_root)
    event["status"] = "done"
    event["verify"] = "ok"
    event["summary"] = "已写入 " + "、".join(written)
    return "已写入：" + "、".join(written) + "。请告诉用户文件名，不要声称还有别的文件。"


def _take_write_decision(task: Task, signaled: bool):
    """在同一把锁里决定写不写。确认到的是等待前冻结的正文或字节，取消则一份都不写。"""
    with task.lock:
        decision = dict(task.confirm_result or {})
        payload = task.pending if isinstance(task.pending, dict) else None
        content = payload.get("content") if payload else None
        path = payload.get("path") if payload else None
        workspace_text = payload.get("workspace") if payload else None
        blob = task._offer_blob
        extra = dict(task._offer_extra)
        binary = bool(payload.get("binary")) if payload else False
        cancelled = bool(task.cancel_requested or decision.get("cancelled"))
        approved = bool(signaled and decision.get("approved") and not cancelled)
        can_write = approved and isinstance(path, str) and bool(path) and (
            (binary and isinstance(blob, (bytes, bytearray))) or (not binary and isinstance(content, str))
        )
        task.pending = None
        task._offer_blob = None
        task._offer_extra = {}
        if can_write:
            task.writing = True
            if task.status == "awaiting_confirmation":
                task.status = "running"
            return (
                "write",
                path,
                content if isinstance(content, str) else "",
                _as_bool(decision.get("also_docx")),
                _folder_from_pending(task, workspace_text),
                blob if binary else None,
                extra if _as_bool(decision.get("also_docx")) else {},
            )
        task.writing = False
        if cancelled:
            task.status = "cancelled"
            return "cancelled", None, None, False, None, None, {}
        if task.status == "awaiting_confirmation":
            task.status = "running"
        if not signaled:
            return "timeout", None, None, False, None, None, {}
        return "rejected", None, None, False, None, None, {}


def _folder_from_pending(task: Task, workspace_text) -> Path:
    if isinstance(workspace_text, str) and workspace_text.strip():
        return Path(workspace_text)
    return task.workspace


def _assistant_native(message) -> dict:
    tool_calls = []
    for call in message.tool_calls or []:
        arguments = call.function.arguments
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments or {}, ensure_ascii=False)
        tool_calls.append(
            {
                "id": call.id or f"call_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {"name": call.function.name, "arguments": arguments or "{}"},
            }
        )
    payload: dict = {"role": "assistant", "tool_calls": tool_calls}
    if message.content:
        payload["content"] = message.content
    return payload


def interpret(message) -> tuple[list[Call], str | None]:
    native: list[Call] = []
    for call in message.tool_calls or []:
        native.append(
            Call(
                id=call.id or f"call_{uuid.uuid4().hex[:8]}",
                name=call.function.name or "",
                arguments=_coerce_args(call.function.arguments),
                native=True,
            )
        )
    if native:
        return native, None
    content = message.content if isinstance(message.content, str) else ""
    parsed = parse_tool_payload(content)
    if not isinstance(parsed, dict):
        return [], content
    calls = _calls_from_payload(parsed)
    if calls:
        return calls, None
    if "final" in parsed:
        final = parsed.get("final")
        if isinstance(final, str):
            return [], final
        return [], json.dumps(final, ensure_ascii=False)
    return [], content


def _calls_from_payload(parsed: dict) -> list[Call]:
    items = parsed.get("tool_calls")
    calls: list[Call] = []
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            name, arguments = _name_and_args(item)
            if name in registry.names():
                calls.append(Call(id=f"fallback_{uuid.uuid4().hex[:8]}", name=name, arguments=arguments, native=False))
        return calls
    name, arguments = _name_and_args(parsed)
    if name in registry.names():
        calls.append(Call(id=f"fallback_{uuid.uuid4().hex[:8]}", name=name, arguments=arguments, native=False))
    return calls


def _name_and_args(item: dict) -> tuple[str, dict]:
    function = item.get("function") if isinstance(item.get("function"), dict) else {}
    name = item.get("tool") or item.get("name") or function.get("name") or ""
    arguments = item.get("arguments")
    if arguments is None:
        arguments = function.get("arguments")
    return str(name or ""), _coerce_args(arguments)


def parse_tool_payload(content: str) -> dict | None:
    text = (content or "").strip()
    if not text or not isinstance(text, str):
        return None
    candidates: list[str] = []
    candidates.extend(block.strip() for block in re.findall(r"```(?:json)?\s*([\s\S]*?)```", text, re.I))
    wrapped = re.search(r"<(?:tool_call|tool)>\s*([\s\S]*?)\s*</(?:tool_call|tool)>", text, re.I)
    if wrapped:
        candidates.append(wrapped.group(1).strip())
    candidates.append(text)
    for candidate in candidates:
        found = _payload_in(candidate)
        if found is not None:
            return found
    return None


def _payload_in(candidate: str) -> dict | None:
    direct = _loads_obj(candidate.strip())
    if _is_payload(direct):
        return direct
    sliced = _slice_object(candidate)
    obj = _loads_obj(sliced)
    if not _is_payload(obj):
        return None
    extra = len(candidate.strip()) - len(sliced)
    if candidate.strip().startswith("{") or extra < 80:
        return obj
    return None


def _is_payload(obj) -> bool:
    if not isinstance(obj, dict):
        return False
    if isinstance(obj.get("tool_calls"), list):
        return True
    if "final" in obj:
        return True
    name, _args = _name_and_args(obj)
    return name in registry.names()


def _loads_obj(text: str | None):
    if not text:
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _slice_object(text: str) -> str:
    start = text.find("{")
    if start < 0:
        return ""
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return ""


def _as_bool(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "是"}
    return bool(value)


def _coerce_args(raw) -> dict:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return {}
        try:
            loaded = json.loads(stripped)
        except json.JSONDecodeError:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def tools_were_rejected(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if status not in {400, 422}:
        return False
    parts = [str(exc)]
    body = getattr(exc, "body", None)
    if body is not None:
        try:
            parts.append(json.dumps(body, ensure_ascii=False) if not isinstance(body, str) else body)
        except TypeError:
            parts.append(str(body))
    text = " ".join(parts).lower()
    return "tool" in text or "function" in text


def classify_error(exc: Exception) -> tuple[str, str, str]:
    if isinstance(exc, ConfigError):
        return (
            "config",
            str(exc),
            "密钥写在页面的「连接」里，或放到环境变量 NEWAPI_API_KEY。不要写进代码仓库。",
        )
    if isinstance(exc, AuthenticationError) or (
        isinstance(exc, APIStatusError) and exc.status_code in {401, 403}
    ):
        return (
            "rejected",
            "密钥被拒绝。",
            "到 New API 管理页核对这把 sk- 密钥是否启用、没有过期、还有额度。管理页一般在 http://127.0.0.1:5000 。",
        )
    if isinstance(exc, APIConnectionError):
        return (
            "unreachable",
            "连不上模型网关。",
            "确认 New API 已在所填地址运行。默认是 http://127.0.0.1:3000/v1 。"
            "端口没开时，双击「启动办公助手.bat」，或手动执行 wslc start new-api。",
        )
    if isinstance(exc, APIStatusError):
        detail = _safe_detail(exc)
        if exc.status_code == 404:
            return (
                "model",
                "网关没有这个接口或模型。",
                "地址要带到 /v1。默认有 deepseek-flash 和 glm-4，页面上添加的名字也要和渠道里的一致。",
            )
        return (
            "gateway",
            f"网关返回 {exc.status_code}。{detail}".strip(),
            "看 New API 的日志。常见原因是模型名和渠道不一致，或额度用完。",
        )
    return ("gateway", "调用模型时出错。", str(exc)[:180])


def _safe_detail(exc: APIStatusError) -> str:
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and error.get("message"):
            text = str(error["message"])
        else:
            text = json.dumps(body, ensure_ascii=False)
    else:
        text = str(getattr(exc, "message", "") or exc)
    return text.replace("\n", " ")[:180]


_RETRY_MARKERS = ("没有这个文件", "读不出来", "没有打开这个链接", "没有写进去", "工具执行失败")
_STOP_MARKERS = ("跳出", "不在工作区", "只能使用工作区", "不交给", "不在本次任务", "内网", "只打开", "内容是空的", "步骤是空的")


def _needs_retry(name: str, result: str) -> bool:
    if not registry.retries(name):
        return False
    text = result or ""
    if any(mark in text for mark in _STOP_MARKERS):
        return False
    return any(mark in text for mark in _RETRY_MARKERS)


def _mark_verified(task: Task, name: str, result: str) -> None:
    if name not in {"read_file", "list_files", "fetch_url"}:
        return
    if _needs_retry(name, result) or any(mark in (result or "") for mark in _STOP_MARKERS):
        return
    if name == "read_file" and "文件 " not in (result or ""):
        return
    with task.lock:
        for event in reversed(task.events):
            if event.get("kind") == "tool" and event.get("name") == name and event.get("status") == "done":
                event["verify"] = "ok"
                break
    task._changed()


def _expected_bytes(written, path, content, blob, extra) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    extras = extra if isinstance(extra, dict) else {}
    for rel in written:
        if rel == path and isinstance(blob, (bytes, bytearray)):
            found[rel] = bytes(blob)
        elif rel == path and isinstance(content, str):
            found[rel] = content.encode("utf-8")
        elif rel in extras and isinstance(extras[rel], (bytes, bytearray)):
            found[rel] = bytes(extras[rel])
    return found


def _saved_matches(root, written, expected: dict[str, bytes]) -> bool:
    folder = Path(root)
    for rel in written:
        target = folder / rel
        if not target.is_file() or target.stat().st_size <= 0:
            return False
        wanted = expected.get(rel)
        if wanted is not None and target.read_bytes() != wanted:
            return False
    return True


def _messages_for_model(task: Task) -> list[dict]:
    with task.lock:
        messages = copy.deepcopy(task.messages)
        plan = list(task.plan)
        files = list(task.deliverables)
    if _message_size(messages) <= MAX_PROMPT_CHARS:
        return messages
    system = [item for item in messages if item.get("role") == "system"][:1]
    tail = messages[-8:]
    if system and tail and tail[0] is system[0]:
        tail = tail[1:]
    note = "前面的步骤已省略。"
    if plan:
        note += "计划：" + "；".join(plan) + "。"
    if files:
        note += "已有文件：" + "、".join(files) + "。"
    return system + [{"role": "system", "content": note}] + tail


def _message_size(messages: list[dict]) -> int:
    total = 0
    for item in messages:
        content = item.get("content")
        if isinstance(content, str):
            total += len(content)
    return total


def _install_tools() -> None:
    handlers = {
        "set_plan": (_tool_plan, False),
        "list_files": (_tool_list, True),
        "read_file": (_tool_read, True),
        "fetch_url": (_tool_fetch, True),
        "search_knowledge": (_tool_search_knowledge, True),
        "write_file": (_tool_write, False),
    }
    for spec in TOOL_SPECS:
        function = spec["function"]
        handler, retry = handlers[function["name"]]
        registry.register(
            function["name"],
            function["description"],
            function["parameters"],
            handler,
            retry=retry,
        )


_install_tools()
