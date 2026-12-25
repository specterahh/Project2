"""会议纪要完整工作流：研读 → 撰写 → 审阅 → 自动验收 → 人工确认保存。

页面上传或选择材料后启动。过程记录落在 meeting_workflow.sqlite，不含密钥。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import tools

WF_DB = "meeting_workflow.sqlite"

# 这条工作流单独的上限；页面和过程记录都会写出来。
MAX_STEPS = 18
MAX_SECONDS = 180

ROLE_SPECS = {
    "researcher": {
        "id": "researcher",
        "name": "材料研读",
        "duty": "读材料，摘出议题、结论、待办、负责人、截止时间，并标出原文位置。不编造材料里没有的内容。",
        "handoff_to": "writer",
        "handoff_must_include": [
            "materials",
            "topics",
            "conclusions",
            "action_items",
            "source_quotes",
            "gaps",
            "conflicts",
        ],
    },
    "writer": {
        "id": "writer",
        "name": "文稿撰写",
        "duty": "按固定格式写会议纪要和待办清单。材料未写明的负责人或截止时间标成「材料未写明」，不要编。",
        "handoff_to": "reviewer",
        "handoff_must_include": ["minutes_md", "todos_md", "based_on"],
    },
    "reviewer": {
        "id": "reviewer",
        "name": "核对审阅",
        "duty": "对照原材料检查缺项、依据和编造。有问题就写清缺什么，交回补充；没有问题就交去自动验收。",
        "handoff_to": "acceptance",
        "handoff_must_include": ["issues", "ok_to_accept", "notes"],
    },
}

SKILL_INSTRUCTIONS = {
    "researcher": (
        "【材料研读技能】\n"
        "1. 用工具列出并读取选定材料，只依据原文。\n"
        "2. 摘出：议题、结论、待办事项、负责人、截止时间。\n"
        "3. 每条都附原文摘句和来源文件名。\n"
        "4. 材料没写负责人或截止时间时，在 gaps 里写明，不要补名字或日期。\n"
        "5. 同一事项两处说法不一致时写入 conflicts。\n"
        "6. 交接给文稿撰写的内容必须是固定结构："
        "materials / topics / conclusions / action_items / source_quotes / gaps / conflicts。"
    ),
    "writer": (
        "【文稿撰写技能】\n"
        "1. 只使用研读交接里的内容，不新增人名、日期、结论。\n"
        "2. 会议纪要 Markdown 固定小节：# 会议纪要、## 基本信息、## 议题、## 结论、## 待办。\n"
        "3. 结论每条一行；待办每条必须含：事项、负责人、截止时间。缺则写「材料未写明」。\n"
        "4. 另写待办清单，表格列：事项 | 负责人 | 截止时间 | 备注。\n"
        "5. 交接给核对审阅：minutes_md、todos_md、based_on（用到的交接摘要）。"
    ),
    "reviewer": (
        "【核对审阅技能】\n"
        "1. 对照原材料全文，检查纪要和待办是否缺必填项。\n"
        "2. 负责人、截止时间、结论、待办事项必须能在原文中找到，或明确写「材料未写明」。\n"
        "3. 发现编造、缺项或冲突时，issues 里写具体问题，ok_to_accept=false，交回补充。\n"
        "4. 没有问题则 ok_to_accept=true。"
    ),
}

UNSTATED = "材料未写明"

# 原文里常见的截止时间说法：「周四中午前」「下周三前」「本周五」「12月30日前」「2026-12-30」
DEADLINE_PHRASE = re.compile(
    r"((?:本|下|这)?(?:周|星期|礼拜)[一二三四五六日天末](?:上午|下午|中午|晚上|下班)?(?:之|以)?(?:前|后)?"
    r"|[0-9]{4}[-/年][0-9]{1,2}[-/月][0-9]{1,2}日?(?:前|后)?"
    r"|[0-9]{1,2}\s*月\s*[0-9]{1,2}\s*[日号](?:前|后)?"
    r"|(?:今天|明天|后天|本月底|月底|月末|年底)(?:上午|下午|中午|下班)?(?:前|后)?"
    r"|[0-9]+\s*(?:个)?(?:工作日|天|小时)(?:内|之内|后)?)"
)


class WorkflowError(Exception):
    pass


@dataclass
class WorkflowRun:
    id: str
    created_at: str
    status: str = "queued"
    title: str = "会议纪要与待办"
    materials: list[dict] = field(default_factory=list)
    steps_used: int = 0
    max_steps: int = MAX_STEPS
    max_seconds: int = MAX_SECONDS
    started_at: float | None = None
    finished_at: float | None = None
    stop_reason: str = ""
    current_role: str = ""
    handoffs: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    research: dict = field(default_factory=dict)
    draft: dict = field(default_factory=dict)
    review: dict = field(default_factory=dict)
    acceptance: dict = field(default_factory=dict)
    pending_save: dict | None = None
    saved_files: list[str] = field(default_factory=list)
    source_text: str = ""
    interrupt_requested: bool = False
    model_name: str = ""
    model_calls: int = 0
    model_calls_by_role: dict = field(default_factory=dict)
    seq: int = 0
    lock: threading.RLock = field(default_factory=threading.RLock)

    def public(self) -> dict:
        with self.lock:
            elapsed = 0.0
            if self.started_at:
                end = self.finished_at or time.time()
                elapsed = max(0.0, end - self.started_at)
            return {
                "id": self.id,
                "created_at": self.created_at,
                "status": self.status,
                "title": self.title,
                "materials": list(self.materials),
                "steps_used": self.steps_used,
                "max_steps": self.max_steps,
                "max_seconds": self.max_seconds,
                "elapsed_seconds": round(elapsed, 1),
                "stop_reason": self.stop_reason,
                "current_role": self.current_role,
                "role_specs": ROLE_SPECS,
                "skill_instructions": SKILL_INSTRUCTIONS,
                "handoffs": list(self.handoffs),
                "events": list(self.events),
                "research": self.research,
                "draft": {
                    "minutes_md": (self.draft or {}).get("minutes_md", ""),
                    "todos_md": (self.draft or {}).get("todos_md", ""),
                    "based_on": (self.draft or {}).get("based_on", ""),
                },
                "review": self.review,
                "acceptance": self.acceptance,
                "pending_save": self.pending_save,
                "saved_files": list(self.saved_files),
                "model_name": self.model_name,
                "model_calls": self.model_calls,
                "model_calls_by_role": dict(self.model_calls_by_role),
                "limits_note": f"步数上限 {self.max_steps}，总时间上限 {self.max_seconds} 秒",
            }


class WorkflowStore:
    def __init__(self, path: Path | None):
        self.path = Path(path) if path else None
        self._lock = threading.RLock()
        self._mem: dict[str, dict] = {}
        self.runs: dict[str, WorkflowRun] = {}

    def open(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workflows ("
                "id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload TEXT NOT NULL)"
            )

    def _session(self):
        assert self.path is not None
        conn = sqlite3.connect(self.path, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        return _closing(conn)

    def save(self, run: WorkflowRun) -> None:
        payload = run.public()
        # 运行中的内部字段也要能恢复
        payload["_source_text"] = run.source_text
        payload["_interrupt_requested"] = run.interrupt_requested
        text = json.dumps(payload, ensure_ascii=False)
        with self._lock:
            if self.path is None:
                self._mem[run.id] = payload
                return
            with self._session() as conn:
                conn.execute(
                    "INSERT INTO workflows (id, created_at, payload) VALUES (?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                    (run.id, run.created_at, text),
                )

    def load_all(self) -> list[dict]:
        with self._lock:
            if self.path is None:
                rows = list(self._mem.values())
            else:
                with self._session() as conn:
                    raw = conn.execute(
                        "SELECT payload FROM workflows ORDER BY rowid DESC"
                    ).fetchall()
                rows = [json.loads(r[0]) for r in raw]
        # 去掉内部字段
        out = []
        for row in rows:
            item = {k: v for k, v in row.items() if not k.startswith("_")}
            out.append(item)
        return out

    def get_payload(self, workflow_id: str) -> dict | None:
        with self._lock:
            if self.path is None:
                row = self._mem.get(workflow_id)
                return dict(row) if row else None
            with self._session() as conn:
                hit = conn.execute(
                    "SELECT payload FROM workflows WHERE id=?", (workflow_id,)
                ).fetchone()
            if not hit:
                return None
            return json.loads(hit[0])


class _closing:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.commit()
        self.conn.close()


def _now_label() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def add_event(run: WorkflowRun, kind: str, summary: str, **extra: Any) -> dict:
    with run.lock:
        run.seq += 1
        event = {
            "id": run.seq,
            "kind": kind,
            "summary": summary,
            "at": _now_label(),
            "role": run.current_role,
            "step": run.steps_used,
            **extra,
        }
        run.events.append(event)
        return event


def bump_step(run: WorkflowRun, summary: str, pause: float = 0.0) -> None:
    run.steps_used += 1
    add_event(run, "step", summary)
    wait = pause if pause > 0 else float(getattr(run, "_step_pause", 0) or 0)
    if wait > 0:
        end = time.time() + wait
        while time.time() < end:
            if run.interrupt_requested:
                break
            time.sleep(0.05)


def check_limits(run: WorkflowRun) -> str | None:
    if run.interrupt_requested:
        return "任务已中断"
    if run.steps_used >= run.max_steps:
        return f"已达到步数上限 {run.max_steps}"
    if run.started_at and (time.time() - run.started_at) >= run.max_seconds:
        return f"已达到总时间上限 {run.max_seconds} 秒"
    return None


def record_handoff(run: WorkflowRun, from_role: str, to_role: str, payload: dict, reason: str) -> dict:
    item = {
        "id": _new_id(),
        "from_role": from_role,
        "to_role": to_role,
        "from_name": ROLE_SPECS.get(from_role, {}).get("name", from_role),
        "to_name": ROLE_SPECS.get(to_role, {}).get("name", to_role)
        if to_role in ROLE_SPECS
        else ("自动验收" if to_role == "acceptance" else to_role),
        "reason": reason,
        "at": _now_label(),
        "payload": payload,
    }
    run.handoffs.append(item)
    add_event(
        run,
        "handoff",
        f"{item['from_name']} → {item['to_name']}：{reason}",
        handoff_id=item["id"],
    )
    return item


def _normalize_text(text: str) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def read_material_texts(workspace: Path, materials: list[dict]) -> tuple[str, list[dict]]:
    """用工作区工具读材料，返回合并正文和每份摘要。"""
    chunks: list[str] = []
    details: list[dict] = []
    for item in materials:
        rel = str(item.get("path") or "").strip()
        name = str(item.get("name") or rel)
        if not rel:
            details.append({"name": name, "path": rel, "ok": False, "error": "没有路径"})
            continue
        try:
            # 复用现有工具：只读工作区相对路径
            body = tools.read_file(workspace, rel)
        except tools.ToolError as exc:
            details.append({"name": name, "path": rel, "ok": False, "error": str(exc)})
            continue
        except Exception as exc:  # noqa: BLE001
            details.append({"name": name, "path": rel, "ok": False, "error": str(exc)})
            continue
        text = _normalize_text(str(body))
        details.append({"name": name, "path": rel, "ok": True, "chars": len(text)})
        chunks.append(f"【材料:{name}】\n{text}")
    return "\n\n".join(chunks).strip(), details


def _split_lines(block: str) -> list[str]:
    lines = []
    for raw in _normalize_text(block).split("\n"):
        line = raw.strip()
        if not line:
            continue
        # 只去掉列表符号和「1.」「2、」这类编号，不能把「2026-12-25」开头的日期也去掉
        line = re.sub(r"^(?:[-*•·]+\s*|\d{1,3}[.、)）]\s*(?!\d)|[（(]\d{1,3}[)）]\s*)", "", line).strip()
        if line:
            lines.append(line)
    return lines


def _find_section(text: str, headers: tuple[str, ...]) -> str:
    # 找到第一个匹配标题后的段落，直到下一个标题
    pattern = re.compile(
        r"(?im)^\s*(?:【)?(?:" + "|".join(re.escape(h) for h in headers) + r")(?:】)?\s*[:：]?\s*$"
    )
    matches = list(pattern.finditer(text))
    if not matches:
        # 行内「标题：内容」
        inline = re.compile(
            r"(?im)^\s*(?:" + "|".join(re.escape(h) for h in headers) + r")\s*[:：]\s*(.+)$"
        )
        found = [m.group(1).strip() for m in inline.finditer(text) if m.group(1).strip()]
        return "\n".join(found)
    start = matches[0].end()
    # 下一个疑似标题
    nxt = re.compile(r"(?im)^\s*(?:【)?[\u4e00-\u9fffA-Za-z]{1,12}(?:】)?\s*[:：]?\s*$")
    end = len(text)
    for m in nxt.finditer(text, start):
        title = m.group(0).strip().strip("【】").strip(":：")
        if title and title not in headers and len(title) <= 12:
            end = m.start()
            break
    return text[start:end].strip()


def _extract_owner_deadline(line: str) -> tuple[str, str, str]:
    owner = UNSTATED
    deadline = UNSTATED
    raw = line.strip()
    m_item = re.search(r"事项\s*[:：]\s*([^；;]+)", raw)
    body = m_item.group(1).strip() if m_item else raw
    m_owner = re.search(r"(?:负责人|责任人|主办)\s*[:：]?\s*([^\s，,；;]+)", raw)
    if m_owner:
        owner = m_owner.group(1).strip()
    m_due = re.search(
        r"(?:截止(?:时间|日期)?|完成时间|时限|期限)\s*[:：]?\s*([^\s，,；;]+(?:\s*[前后])?)",
        raw,
    )
    if m_due:
        deadline = m_due.group(1).strip()
    elif not m_item:
        # 没有「截止时间：」标签时，只认时间说法本身，例如「周四中午前」「下周三前」，不把后面的动词带进来
        m_due2 = re.search(DEADLINE_PHRASE, raw)
        if m_due2:
            deadline = m_due2.group(1).strip()
    body = re.sub(r"^[－\-·•]+\s*", "", body).strip()
    body = re.sub(r"^事项\s*[:：]\s*", "", body).strip()
    body = re.sub(r"[；;]\s*$", "", body).strip()
    return body or raw, owner, deadline


def extract_research(source_text: str, materials: list[dict]) -> dict:
    text = _normalize_text(source_text)
    topics = _split_lines(_find_section(text, ("议题", "讨论议题", "议程")))
    if not topics:
        topics = [
            ln
            for ln in _split_lines(text)
            if re.match(r"^\d+[\.、]", ln) or ln.startswith("议题")
        ][:8]

    conclusions = _split_lines(_find_section(text, ("结论", "约定", "决议", "达成一致")))
    if not conclusions:
        conclusions = _split_lines(_find_section(text, ("讨论",)))

    action_block = _find_section(text, ("待办", "待办事项", "行动项", "约定", "任务"))
    action_lines = _split_lines(action_block) if action_block else []
    if not action_lines:
        for ln in _split_lines(text):
            if any(k in ln for k in ("负责", "截止", "前交", "待办", "周三前", "周四前")):
                action_lines.append(ln)

    action_items = []
    gaps = []
    for ln in action_lines:
        item, owner, deadline = _extract_owner_deadline(ln)
        if owner == UNSTATED:
            gaps.append(f"待办「{item}」未写明负责人")
        if deadline == UNSTATED:
            gaps.append(f"待办「{item}」未写明截止时间")
        quote = ln if ln in text else item
        action_items.append(
            {
                "item": item,
                "owner": owner,
                "deadline": deadline,
                "quote": quote[:200],
            }
        )

    if not conclusions and action_items:
        conclusions = [a["item"] for a in action_items[:3]]

    source_quotes = []
    for c in conclusions[:10]:
        source_quotes.append({"field": "conclusion", "text": c, "quote": c[:200]})
    for a in action_items[:10]:
        source_quotes.append(
            {
                "field": "action",
                "text": a["item"],
                "quote": a.get("quote") or a["item"],
                "owner": a["owner"],
                "deadline": a["deadline"],
            }
        )

    conflicts = find_conflicts(text, action_items, conclusions)

    meta = {}
    for key, labels in (
        ("time", ("时间", "会议时间")),
        ("place", ("地点", "会议地点")),
        ("attendees", ("参会", "出席", "参会人")),
    ):
        sec = _find_section(text, labels)
        if sec:
            meta[key] = _split_lines(sec)[0] if _split_lines(sec) else sec.split("\n")[0].strip()
        else:
            m = re.search(
                rf"(?m)^\s*(?:{'|'.join(labels)})\s*[:：]\s*(.+)$",
                text,
            )
            if m:
                meta[key] = m.group(1).strip()

    return {
        "materials": [
            {"name": m.get("name"), "path": m.get("path")}
            for m in materials
            if m.get("path")
        ],
        "meta": meta,
        "topics": topics,
        "conclusions": conclusions,
        "action_items": action_items,
        "source_quotes": source_quotes,
        "gaps": gaps,
        "conflicts": conflicts,
    }


def find_conflicts(source_text: str, action_items: list[dict], conclusions: list[str]) -> list[str]:
    conflicts: list[str] = []
    text = _normalize_text(source_text)
    # 显式冲突标记
    for ln in _split_lines(text):
        if any(k in ln for k in ("冲突", "不一致", "互相矛盾", "说法不同", "一说", "另一说")):
            conflicts.append(ln)
    # 同一事项两个不同截止时间
    by_item: dict[str, set[str]] = {}
    for a in action_items:
        key = a["item"][:20]
        by_item.setdefault(key, set()).add(a.get("deadline") or UNSTATED)
    for key, dues in by_item.items():
        real = {d for d in dues if d != UNSTATED}
        if len(real) >= 2:
            conflicts.append(f"「{key}」出现多个截止时间：{' / '.join(sorted(real))}")
    # 「负责人为A」与「负责人为B」对同一事项
    owner_map: dict[str, set[str]] = {}
    for a in action_items:
        key = a["item"][:20]
        owner_map.setdefault(key, set()).add(a.get("owner") or UNSTATED)
    for key, owners in owner_map.items():
        real = {o for o in owners if o != UNSTATED}
        if len(real) >= 2:
            conflicts.append(f"「{key}」出现多个负责人：{' / '.join(sorted(real))}")
    # 结论互相否定的简单启发：同时出现「同意」和「不同意」同一对象
    for c in conclusions:
        neg = c.replace("同意", "不同意")
        if "同意" in c and neg != c and neg in "\n".join(conclusions):
            conflicts.append(f"结论冲突：同时存在「{c}」与否定表述")
    return conflicts


def render_minutes(research: dict) -> str:
    meta = research.get("meta") or {}
    lines = ["# 会议纪要", "", "## 基本信息"]
    lines.append(f"- 时间：{meta.get('time') or UNSTATED}")
    lines.append(f"- 地点：{meta.get('place') or UNSTATED}")
    lines.append(f"- 参会：{meta.get('attendees') or UNSTATED}")
    lines.append("")
    lines.append("## 议题")
    topics = research.get("topics") or []
    if topics:
        for i, t in enumerate(topics, 1):
            lines.append(f"{i}. {t}")
    else:
        lines.append(f"- {UNSTATED}")
    lines.append("")
    lines.append("## 结论")
    conclusions = research.get("conclusions") or []
    if conclusions:
        for c in conclusions:
            lines.append(f"- {c}")
    else:
        lines.append(f"- {UNSTATED}")
    lines.append("")
    lines.append("## 待办")
    actions = research.get("action_items") or []
    if actions:
        for a in actions:
            lines.append(
                f"- 事项：{a.get('item') or UNSTATED}；负责人：{a.get('owner') or UNSTATED}；"
                f"截止时间：{a.get('deadline') or UNSTATED}"
            )
    else:
        lines.append(f"- 事项：{UNSTATED}；负责人：{UNSTATED}；截止时间：{UNSTATED}")
    lines.append("")
    return "\n".join(lines)


def render_todos(research: dict) -> str:
    lines = [
        "# 待办清单",
        "",
        "| 事项 | 负责人 | 截止时间 | 备注 |",
        "| --- | --- | --- | --- |",
    ]
    actions = research.get("action_items") or []
    if not actions:
        lines.append(f"| {UNSTATED} | {UNSTATED} | {UNSTATED} | |")
    else:
        gaps = set(research.get("gaps") or [])
        for a in actions:
            note = ""
            item = a.get("item") or UNSTATED
            if any(item[:12] in g for g in gaps):
                note = "材料有缺项"
            lines.append(
                f"| {item} | {a.get('owner') or UNSTATED} | {a.get('deadline') or UNSTATED} | {note} |"
            )
    lines.append("")
    return "\n".join(lines)


def review_draft(research: dict, minutes_md: str, todos_md: str, source_text: str) -> dict:
    issues: list[str] = []
    if not minutes_md.strip():
        issues.append("会议纪要正文是空的")
    if not todos_md.strip():
        issues.append("待办清单正文是空的")
    for heading in ("## 结论", "## 待办", "# 会议纪要"):
        if heading not in minutes_md:
            issues.append(f"会议纪要缺少「{heading}」小节")
    if "| 事项 | 负责人 | 截止时间 |" not in todos_md.replace(" ", ""):
        # 宽松：表头可能有空格
        if "负责人" not in todos_md or "截止时间" not in todos_md:
            issues.append("待办清单缺少负责人或截止时间列")

    actions = research.get("action_items") or []
    if not actions:
        issues.append("没有从材料中摘出待办事项")
    for a in actions:
        if not (a.get("item") or "").strip():
            issues.append("存在空的待办事项")
        # 格式里必须出现
        if a.get("owner") and a["owner"] != UNSTATED and a["owner"] not in minutes_md:
            issues.append(f"纪要未写上负责人「{a['owner']}」")
        if a.get("deadline") and a["deadline"] != UNSTATED and a["deadline"] not in minutes_md:
            issues.append(f"纪要未写上截止时间「{a['deadline']}」")

    # 编造检查：纪要里的负责人/截止时间要能在原文或 UNSTATED
    fabricated = detect_fabrication(minutes_md + "\n" + todos_md, source_text)
    issues.extend(fabricated)

    conflicts = research.get("conflicts") or []
    for c in conflicts:
        issues.append(f"材料信息冲突：{c}")

    # 去重并保序
    seen = set()
    uniq = []
    for i in issues:
        if i not in seen:
            seen.add(i)
            uniq.append(i)
    return {
        "issues": uniq,
        "ok_to_accept": not uniq,
        "notes": "未发现问题，可以进入自动验收。" if not uniq else f"共 {len(uniq)} 个问题，需要补充或改写。",
    }


def detect_fabrication(output_text: str, source_text: str) -> list[str]:
    """检查输出里声称的负责人、截止时间是否能在原材料中找到。"""
    issues: list[str] = []
    source = _normalize_text(source_text)
    if not source.strip():
        return ["没有原材料，无法核对是否编造"]

    # 从输出里抓「负责人：xxx」
    for m in re.finditer(r"负责人\s*[:：]\s*([^\s；;|]+)", output_text):
        name = m.group(1).strip()
        if name in {UNSTATED, "—", "-", "/"}:
            continue
        if name not in source:
            issues.append(f"疑似编造负责人「{name}」，原材料中未出现")

    for m in re.finditer(r"截止时间\s*[:：]\s*([^\s；;|]+)", output_text):
        due = m.group(1).strip()
        if due in {UNSTATED, "—", "-", "/"}:
            continue
        if due not in source:
            issues.append(f"疑似编造截止时间「{due}」，原材料中未出现")

    # 表格按行拆列，只看「负责人」「截止时间」两列。备注列（例如「材料有缺项」）不是负责人或截止时间。
    for raw_line in output_text.split("\n"):
        line = raw_line.strip()
        if not line.startswith("|") or line.count("|") < 3:
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        item, owner, due = cells[0], cells[1], cells[2]
        if item in {"事项", ""} or set(item) <= set("-: "):
            continue
        if owner and owner not in {UNSTATED, "负责人"} and not set(owner) <= set("-: ") and owner not in source:
            issues.append(f"疑似编造负责人「{owner}」，原材料中未出现")
        if due and due not in {UNSTATED, "截止时间"} and not set(due) <= set("-: ") and due not in source:
            issues.append(f"疑似编造截止时间「{due}」，原材料中未出现")
    seen: set[str] = set()
    uniq: list[str] = []
    for i in issues:
        if i not in seen:
            seen.add(i)
            uniq.append(i)
    return uniq


def _grounded(text: str, source: str) -> bool:
    """改写过的结论或事项：按标点切开的片段能在原文找到，或大部分相邻两字能在原文找到，就算有依据。"""
    tokens = [t for t in re.split(r"[\s，,。；;：:、（）()「」]", text) if len(t) >= 2]
    if any(t in source for t in tokens):
        return True
    chars = re.sub(r"[\s，,。；;：:、（）()「」]", "", text)
    grams = [chars[i : i + 2] for i in range(len(chars) - 1)]
    if not grams:
        return chars in source
    hit = sum(1 for g in grams if g in source)
    return hit / len(grams) >= 0.6


def accept_output(research: dict, minutes_md: str, todos_md: str, source_text: str) -> dict:
    """自动验收：必填项、原文依据、编造。"""
    checks: list[dict] = []
    ok = True

    def add(name: str, passed: bool, detail: str) -> None:
        nonlocal ok
        checks.append({"name": name, "passed": passed, "detail": detail})
        if not passed:
            ok = False

    # 1) 必填项
    required_ok = True
    missing = []
    if "## 结论" not in minutes_md:
        required_ok = False
        missing.append("会议纪要无结论小节")
    if "## 待办" not in minutes_md:
        required_ok = False
        missing.append("会议纪要无待办小节")
    if "负责人" not in minutes_md or "截止时间" not in minutes_md:
        required_ok = False
        missing.append("待办未同时包含负责人和截止时间字段")
    if "负责人" not in todos_md or "截止时间" not in todos_md:
        required_ok = False
        missing.append("待办清单缺少负责人或截止时间")
    actions = research.get("action_items") or []
    if not actions:
        required_ok = False
        missing.append("没有待办事项")
    for a in actions:
        if not a.get("item"):
            required_ok = False
            missing.append("存在空待办")
            break
        if not a.get("owner"):
            required_ok = False
            missing.append("待办缺负责人字段")
            break
        if not a.get("deadline"):
            required_ok = False
            missing.append("待办缺截止时间字段")
            break
    add("必填项", required_ok, "；".join(missing) if missing else "结论、待办、负责人、截止时间字段齐全")

    # 2) 原文依据
    source = _normalize_text(source_text)
    ground_missing = []
    if not source.strip():
        ground_missing.append("无原材料")
    else:
        for c in research.get("conclusions") or []:
            if c and c != UNSTATED and c not in source:
                # 允许结论是原文子串的压缩；若完全找不到关键片段则失败
                if not _grounded(c, source):
                    ground_missing.append(f"结论缺少原文依据：{c[:40]}")
        for a in actions:
            item = a.get("item") or ""
            if item and item != UNSTATED and item not in source:
                if not _grounded(item, source):
                    ground_missing.append(f"待办缺少原文依据：{item[:40]}")
            owner = a.get("owner") or ""
            if owner and owner != UNSTATED and owner not in source:
                ground_missing.append(f"负责人「{owner}」不在原材料中")
            due = a.get("deadline") or ""
            if due and due != UNSTATED and due not in source:
                ground_missing.append(f"截止时间「{due}」不在原材料中")
    add("原文依据", not ground_missing, "；".join(ground_missing) if ground_missing else "关键信息能在原材料中找到")

    # 3) 编造
    fabricated = detect_fabrication(minutes_md + "\n" + todos_md, source)
    # 冲突视为不能通过验收
    conflicts = research.get("conflicts") or []
    fab_detail = []
    if fabricated:
        fab_detail.extend(fabricated)
    if conflicts:
        fab_detail.extend([f"冲突：{c}" for c in conflicts])
    add("无编造无冲突", not fab_detail, "；".join(fab_detail) if fab_detail else "未发现编造或冲突")

    # 4) 稿件正文：重复「事项：」、日期丢失、截止时间截断、原文写明的负责人漏写
    text_issues = check_draft_text(minutes_md, todos_md, source_text)
    add("稿件格式与日期", not text_issues, "；".join(text_issues) if text_issues else "没有重复的「事项：」，日期和截止时间完整")

    return {
        "passed": ok,
        "checks": checks,
        "summary": "验收通过" if ok else "验收未通过",
        "at": _now_label(),
    }


class ModelCallError(Exception):
    """模型调用失败，或模型没有按约定交出结果。"""


class LimitReached(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


ROLE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出当前工作区里的文件。",
            "parameters": {
                "type": "object",
                "properties": {"subdir": {"type": "string", "description": "子目录，可省略"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取工作区里的一份文件，返回文字。Word、Excel、PDF 返回提取出的文字。",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "工作区内的相对路径"}},
                "required": ["path"],
            },
        },
    },
]

MAX_ROLE_TURNS = 6


def _load_env_file() -> None:
    """本进程还没有网关配置时，从项目目录的 .env 读。只读进环境变量，不打印。"""
    if os.environ.get("NEWAPI_API_KEY"):
        return
    try:
        import workspace_config

        path = workspace_config.install_dir() / ".env"
    except Exception:  # noqa: BLE001
        path = Path(__file__).resolve().parent / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def default_model_caller(messages: list[dict], tools_spec: list[dict], timeout: float) -> dict:
    """通过本机 New API 调用模型。失败直接抛 ModelCallError，不做规则兜底。"""
    _load_env_file()
    from openai import OpenAI

    base = (os.environ.get("NEWAPI_BASE_URL", "") or "http://127.0.0.1:3000/v1").strip().rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    key = (os.environ.get("NEWAPI_API_KEY", "") or "").strip()
    model = (os.environ.get("NEWAPI_MODEL", "") or "deepseek-flash").strip()
    if not key:
        raise ModelCallError("没有配置 New API 密钥，模型调用失败")
    client = OpenAI(base_url=base, api_key=key, timeout=max(5.0, timeout), max_retries=0)
    try:
        response = client.chat.completions.create(
            model=model,
            messages=messages,
            tools=tools_spec,
            temperature=0.2,
        )
    except Exception as exc:  # noqa: BLE001
        text = str(exc).replace(key, "***") if key else str(exc)
        raise ModelCallError(f"{type(exc).__name__}: {text[:300]}") from exc
    if not response.choices:
        raise ModelCallError("模型没有返回内容")
    message = response.choices[0].message
    calls = []
    for call in message.tool_calls or []:
        calls.append(
            {
                "id": call.id,
                "name": call.function.name,
                "arguments": call.function.arguments or "{}",
            }
        )
    return {
        "content": message.content or "",
        "tool_calls": calls,
        "model": getattr(response, "model", None) or model,
    }


def _parse_args(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _extract_json(text: str) -> dict | None:
    body = (text or "").strip()
    if not body:
        return None
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", body, re.S)
    candidates = []
    if fence:
        candidates.append(fence.group(1))
    start = body.find("{")
    end = body.rfind("}")
    if start >= 0 and end > start:
        candidates.append(body[start : end + 1])
    for cand in candidates:
        try:
            data = json.loads(cand)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def _run_tool(workspace: Path, name: str, args: dict) -> tuple[str, bool]:
    try:
        if name == "list_files":
            return str(tools.list_files(workspace, str(args.get("subdir") or ""))), True
        if name == "read_file":
            path = str(args.get("path") or "").strip()
            if not path:
                return "read_file 需要 path", False
            return str(tools.read_file(workspace, path)), True
        return f"没有这个工具：{name}。只能用 list_files 和 read_file。", False
    except tools.ToolError as exc:
        return f"工具出错：{exc}", False
    except Exception as exc:  # noqa: BLE001
        return f"工具出错：{exc}", False


def _guard(run: WorkflowRun, store: WorkflowStore) -> None:
    reason = check_limits(run)
    if reason:
        raise LimitReached(reason)


def _remaining_seconds(run: WorkflowRun) -> float:
    if not run.started_at:
        return float(run.max_seconds)
    return float(run.max_seconds) - (time.time() - run.started_at)


def _is_rate_limit(exc: Exception) -> bool:
    text = str(exc)
    return "429" in text or "RateLimit" in type(exc).__name__ or "request limit" in text


def _wait_with_checks(run: WorkflowRun, store: WorkflowStore, seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        _guard(run, store)
        time.sleep(0.2)


def run_role_agent(
    run: WorkflowRun,
    store: WorkflowStore,
    workspace: Path,
    role: str,
    task_text: str,
    caller: Callable[..., dict],
    *,
    must_read: bool,
) -> dict:
    """一个角色的 Agent 循环：模型决定调用工具，看到工具结果后继续，最后交出 JSON。"""
    spec = ROLE_SPECS[role]
    run.current_role = role
    system = (
        f"你是办公助手里的「{spec['name']}」角色。职责：{spec['duty']}\n\n"
        + SKILL_INSTRUCTIONS[role]
        + "\n\n你可以调用工具 list_files 和 read_file。需要看材料时先调用 read_file，看过工具返回的内容再继续。"
        "\n如果接口不支持函数调用，就只输出一个 JSON：{\"tool\":\"read_file\",\"arguments\":{\"path\":\"...\"}}。"
        "\n做完后只输出一个 JSON 对象，不要加解释。"
    )
    messages: list[dict] = [
        {"role": "system", "content": system},
        {"role": "user", "content": task_text},
    ]
    read_ok = False
    nudged_read = False
    nudged_json = False
    for _turn in range(MAX_ROLE_TURNS):
        _guard(run, store)
        remaining = _remaining_seconds(run)
        if remaining <= 1:
            raise LimitReached(f"已达到总时间上限 {run.max_seconds} 秒")
        bump_step(run, f"{spec['name']}：调用模型 {run.model_name or ''}".strip())
        run.model_calls += 1
        run.model_calls_by_role[role] = run.model_calls_by_role.get(role, 0) + 1
        reply = None
        rate_waits = 0
        while reply is None:
            try:
                reply = caller(messages, ROLE_TOOLS, min(90.0, max(5.0, _remaining_seconds(run))))
            except LimitReached:
                raise
            except Exception as exc:  # noqa: BLE001
                # 网关每分钟只放 5 次请求。碰到这个限制时等一会儿再调同一个模型，不算失败，也不换规则拼接。
                if _is_rate_limit(exc) and rate_waits < 3 and _remaining_seconds(run) > 70:
                    rate_waits += 1
                    add_event(
                        run,
                        "model",
                        f"{spec['name']}：网关限制每分钟 5 次请求，等 61 秒后重新调用模型（第 {rate_waits} 次等待）",
                    )
                    store.save(run)
                    _wait_with_checks(run, store, 61.0)
                    continue
                if isinstance(exc, ModelCallError):
                    add_event(run, "model", f"{spec['name']}：模型调用失败：{exc}", status="error")
                    store.save(run)
                    raise
                add_event(run, "model", f"{spec['name']}：模型调用失败：{exc}", status="error")
                store.save(run)
                raise ModelCallError(str(exc)[:300]) from exc
        if reply.get("model"):
            run.model_name = str(reply["model"])
        content = str(reply.get("content") or "")
        tool_calls = list(reply.get("tool_calls") or [])
        parsed = None if tool_calls else _extract_json(content)
        if not tool_calls and parsed and parsed.get("tool"):
            tool_calls = [
                {
                    "id": "text-" + uuid.uuid4().hex[:8],
                    "name": str(parsed.get("tool")),
                    "arguments": parsed.get("arguments") or {},
                    "text_mode": True,
                }
            ]
        if tool_calls:
            names = "、".join(str(c.get("name")) for c in tool_calls)
            add_event(run, "model", f"{spec['name']}：模型决定调用工具 {names}")
            if all(c.get("text_mode") for c in tool_calls):
                messages.append({"role": "assistant", "content": content})
            else:
                messages.append(
                    {
                        "role": "assistant",
                        "content": content or None,
                        "tool_calls": [
                            {
                                "id": c["id"],
                                "type": "function",
                                "function": {
                                    "name": c["name"],
                                    "arguments": c["arguments"]
                                    if isinstance(c["arguments"], str)
                                    else json.dumps(c["arguments"], ensure_ascii=False),
                                },
                            }
                            for c in tool_calls
                        ],
                    }
                )
            for call in tool_calls:
                _guard(run, store)
                args = _parse_args(call.get("arguments"))
                bump_step(run, f"{spec['name']}：执行工具 {call.get('name')}")
                result, ok = _run_tool(workspace, str(call.get("name")), args)
                if call.get("name") == "read_file" and ok:
                    read_ok = True
                add_event(
                    run,
                    "tool",
                    f"{spec['name']}：工具 {call.get('name')} 返回 {len(result)} 字",
                    name=call.get("name"),
                    arguments=args,
                    preview=result[:600],
                    status="ok" if ok else "error",
                )
                if call.get("text_mode"):
                    messages.append({"role": "user", "content": f"工具 {call.get('name')} 的结果：\n{result}"})
                else:
                    messages.append(
                        {"role": "tool", "tool_call_id": call["id"], "content": result[:12000]}
                    )
            store.save(run)
            continue

        add_event(
            run,
            "model",
            f"{spec['name']}：模型返回结果" + ("" if parsed else "，但不是 JSON"),
            preview=content[:400],
        )
        if must_read and not read_ok:
            if nudged_read:
                raise ModelCallError(f"{spec['name']}没有调用 read_file 读取材料，无法确认依据")
            nudged_read = True
            messages.append({"role": "assistant", "content": content or ""})
            messages.append(
                {
                    "role": "user",
                    "content": "你还没有用 read_file 读取材料。请先调用 read_file 读取选定材料，看到结果后再输出 JSON。",
                }
            )
            store.save(run)
            continue
        if parsed is None:
            if nudged_json:
                raise ModelCallError(f"{spec['name']}两次都没有按约定输出 JSON")
            nudged_json = True
            messages.append({"role": "assistant", "content": content or ""})
            messages.append({"role": "user", "content": "请只输出一个 JSON 对象，按技能里规定的字段。"})
            store.save(run)
            continue
        store.save(run)
        return parsed
    raise ModelCallError(f"{spec['name']}在 {MAX_ROLE_TURNS} 轮内没有交出结果")


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def normalize_research(data: dict, materials: list[dict]) -> dict:
    actions = []
    for raw in _as_list(data.get("action_items")):
        if isinstance(raw, str):
            raw = {"item": raw}
        if not isinstance(raw, dict):
            continue
        item = str(raw.get("item") or "").strip()
        item = re.sub(r"^事项\s*[:：]\s*", "", item).strip()
        owner = str(raw.get("owner") or "").strip() or UNSTATED
        deadline = str(raw.get("deadline") or "").strip() or UNSTATED
        actions.append(
            {
                "item": item,
                "owner": owner,
                "deadline": deadline,
                "quote": str(raw.get("quote") or "").strip()[:300],
            }
        )
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    quotes = []
    for q in _as_list(data.get("source_quotes")):
        if isinstance(q, dict):
            quotes.append(q)
        elif isinstance(q, str):
            quotes.append({"quote": q})
    return {
        "materials": [
            {"name": m.get("name"), "path": m.get("path")} for m in materials if m.get("path")
        ],
        "meta": {k: str(v).strip() for k, v in meta.items() if v is not None},
        "topics": [str(t).strip() for t in _as_list(data.get("topics")) if str(t).strip()],
        "conclusions": [str(c).strip() for c in _as_list(data.get("conclusions")) if str(c).strip()],
        "action_items": actions,
        "source_quotes": quotes,
        "gaps": [str(g).strip() for g in _as_list(data.get("gaps")) if str(g).strip()],
        "conflicts": [str(c).strip() for c in _as_list(data.get("conflicts")) if str(c).strip()],
    }


def _material_lines(run: WorkflowRun) -> str:
    return "\n".join(
        f"- {m.get('name') or m.get('path')}（路径：{m.get('path')}）" for m in run.materials
    )


def researcher_task(run: WorkflowRun, issues: list[str] | None) -> str:
    text = (
        "选定材料：\n" + _material_lines(run) + "\n\n"
        "请先用 read_file 读取上面每一份材料，再摘录。\n"
        "最后输出 JSON，字段：\n"
        "{\"meta\":{\"time\":\"\",\"place\":\"\",\"attendees\":\"\"},"
        "\"topics\":[\"\"],\"conclusions\":[\"\"],"
        "\"action_items\":[{\"item\":\"\",\"owner\":\"\",\"deadline\":\"\",\"quote\":\"原文摘句\"}],"
        "\"source_quotes\":[{\"field\":\"\",\"quote\":\"\"}],\"gaps\":[\"\"],\"conflicts\":[\"\"]}\n"
        "要求：\n"
        "- meta.time 照抄原文的会议时间，日期和时间都要保留，例如「2026-12-25 15:00」。\n"
        "- item 只写事项本身，不要带「事项：」前缀，也不要把截止时间或负责人写进 item。\n"
        "- 原文没写负责人时 owner 写「材料未写明」，不要从参会人里挑一个。\n"
        "- deadline 只写时间说法本身，例如「周四中午前」「下周三前」，不要带后面的动词；原文没写就写「材料未写明」。\n"
        "- 「约定」里写明要做的事算待办；议题里写明要在某个时间前完成的事（例如「下周三前要给客户一份书面说明」）也算待办，截止时间写原文的时间说法；只是写作要求或说明的句子放进结论，不必算待办。\n"
        "- 同一事项出现不同负责人或截止时间，或原文说明互相冲突，写进 conflicts。"
    )
    if issues:
        text += (
            "\n\n核对审阅退回了上一稿，指出这些问题：\n"
            + "\n".join(f"- {i}" for i in issues)
            + "\n上一稿的研读结果：\n"
            + json.dumps(run.research, ensure_ascii=False)
            + "\n请重新读材料，针对这些问题补充或改正后再输出 JSON。"
        )
    return text


def writer_task(run: WorkflowRun, handoff: dict, issues: list[str] | None) -> str:
    text = (
        "材料研读交给你的内容：\n"
        + json.dumps(handoff, ensure_ascii=False, indent=1)
        + "\n\n原材料路径：\n"
        + _material_lines(run)
        + "\n需要核对原文时可以调用 read_file。\n"
        "请输出 JSON：{\"minutes_md\":\"...\",\"todos_md\":\"...\",\"based_on\":\"用到了交接里的哪些内容\"}\n"
        "minutes_md 是会议纪要 Markdown，依次包含：# 会议纪要、## 基本信息（- 时间、- 地点、- 参会）、## 议题、## 结论、## 待办。\n"
        "时间照抄 meta.time，保留日期。## 待办 每条写成「- 事项：…；负责人：…；截止时间：…」，「事项：」只出现一次。\n"
        "todos_md 是待办清单 Markdown：# 待办清单，表格列 | 事项 | 负责人 | 截止时间 | 备注 |。"
        "负责人或截止时间是「材料未写明」时，备注写「材料有缺项」，否则备注留空。\n"
        "只能使用交接内容和原文里的信息，不要补人名或日期。"
    )
    if issues:
        text += (
            "\n\n核对审阅指出这些问题：\n"
            + "\n".join(f"- {i}" for i in issues)
            + "\n上一稿：\n会议纪要：\n"
            + str((run.draft or {}).get("minutes_md", ""))
            + "\n待办清单：\n"
            + str((run.draft or {}).get("todos_md", ""))
            + "\n请改正后重新输出 JSON。"
        )
    return text


def reviewer_task(run: WorkflowRun, research_handoff: dict, draft: dict) -> str:
    return (
        "原材料路径：\n"
        + _material_lines(run)
        + "\n请用 read_file 读取原材料，再对照下面的研读交接和文稿。\n\n研读交接：\n"
        + json.dumps(research_handoff, ensure_ascii=False, indent=1)
        + "\n\n会议纪要：\n"
        + str(draft.get("minutes_md", ""))
        + "\n\n待办清单：\n"
        + str(draft.get("todos_md", ""))
        + "\n\n请输出 JSON：{\"issues\":[\"具体问题\"],\"ok_to_accept\":true 或 false,\"notes\":\"审阅意见\"}\n"
        "检查：必填小节和字段是否齐全；负责人、截止时间、结论、事项能否在原文找到；有没有编造的人名或日期；"
        "会议时间是否保留了日期；截止时间有没有被截断或带上动词；有没有重复的「事项：」。"
        "原文没写负责人而稿件写「材料未写明」，这是正确写法，不算问题。备注「材料有缺项」也不算编造。"
        "原材料本身前后矛盾时，写进 issues。没有问题时 issues 为空，ok_to_accept 为 true。"
    )



def check_draft_text(minutes_md: str, todos_md: str, source_text: str) -> list[str]:
    """程序检查稿件正文本身：格式、日期、截断、重复标签。"""
    issues: list[str] = []
    minutes = _normalize_text(minutes_md)
    todos = _normalize_text(todos_md)
    source = _normalize_text(source_text)
    both = minutes + "\n" + todos
    if re.search(r"事项\s*[:：]\s*事项\s*[:：]", both):
        issues.append("正文里重复出现「事项：」")
    if "；；" in both or ";;" in both:
        issues.append("正文里有连续的分号，格式不对")

    # 会议时间要保留日期
    m_src = re.search(r"(?m)^\s*(?:会议)?时间\s*[:：]\s*(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?)", source)
    if m_src and minutes.strip():
        date = m_src.group(1)
        m_out = re.search(r"(?m)^\s*[-*]?\s*(?:会议)?时间\s*[:：]\s*(.+)$", minutes)
        if not m_out:
            issues.append("会议纪要的基本信息里没有会议时间")
        elif date not in m_out.group(1):
            issues.append(f"会议时间丢了日期，原文是「{date}」，纪要写的是「{m_out.group(1).strip()}」")

    # 待办行必须同时有事项、负责人、截止时间
    todo_lines = [
        ln.strip()
        for ln in minutes.split("\n")
        if ln.strip().startswith(("-", "*")) and "负责人" in ln
    ]
    section = minutes.split("## 待办", 1)[1] if "## 待办" in minutes else ""
    section_lines = [ln.strip() for ln in section.split("\n") if ln.strip().startswith(("-", "*"))]
    if "## 待办" in minutes and not section_lines:
        issues.append("会议纪要的待办小节是空的")
    for ln in section_lines:
        if "负责人" not in ln or "截止时间" not in ln:
            issues.append(f"待办行缺少负责人或截止时间：{ln[:40]}")
    del todo_lines

    # 截止时间不能被截断，也不能把后面的动词带进来
    dues: list[str] = []
    for m in re.finditer(r"截止时间\s*[:：]\s*([^\n；;|]+)", minutes):
        dues.append(m.group(1).strip())
    for raw_line in todos.split("\n"):
        line = raw_line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) >= 3 and cells[0] not in {"事项", ""} and not set(cells[0]) <= set("-: "):
            dues.append(cells[2])
    for due in dues:
        if not due or due == UNSTATED:
            continue
        hit = DEADLINE_PHRASE.fullmatch(due)
        if hit:
            continue
        part = DEADLINE_PHRASE.match(due)
        if part and due in source:
            issues.append(f"截止时间「{due}」把时间以外的字也带进来了")
        elif due not in source:
            issues.append(f"截止时间「{due}」在原材料中找不到")

    # 原文写明的负责人，稿件里要出现
    for m in re.finditer(r"(?:负责人|责任人)\s*[:：]\s*([^\s；;，,|]+)", source):
        name = m.group(1).strip()
        if name and name not in minutes:
            issues.append(f"原文写了负责人「{name}」，纪要里没有")
    return issues


def merge_conflicts(source_text: str, research: dict) -> list[str]:
    """冲突以程序对原文的检查为准，同时保留模型研读报出的冲突。"""
    ruled = extract_research(source_text, [])
    out: list[str] = []
    for c in list(ruled.get("conflicts") or []) + list(research.get("conflicts") or []):
        text = str(c).strip()
        # 模型偶尔把材料标题行、读取工具加的文件说明行当成冲突，这两类不算
        if text.startswith("【材料:") or re.match(r"^文件 .+，共 \d+ 字。?$", text):
            continue
        if text and text not in out:
            out.append(text)
    return out



def _fail_model(run: WorkflowRun, store: WorkflowStore, reason: str) -> WorkflowRun:
    run.status = "failed"
    run.stop_reason = reason
    run.pending_save = None
    run.acceptance = {
        "passed": False,
        "checks": [
            {"name": "必填项", "passed": False, "detail": "模型没有完成，未验收"},
            {"name": "原文依据", "passed": False, "detail": "模型没有完成，未验收"},
            {"name": "无编造无冲突", "passed": False, "detail": "模型没有完成，未验收"},
        ],
        "summary": "未完成：" + reason,
        "at": _now_label(),
    }
    add_event(run, "error", reason)
    add_event(run, "acceptance", run.acceptance["summary"], acceptance=run.acceptance)
    return _finish(run, store)


def _program_review(research: dict, minutes_md: str, todos_md: str, source_text: str) -> list[str]:
    review = review_draft(research, minutes_md, todos_md, source_text)
    issues = list(review.get("issues") or [])
    for item in check_draft_text(minutes_md, todos_md, source_text):
        if item not in issues:
            issues.append(item)
    return issues


def run_workflow(
    run: WorkflowRun,
    workspace: Path,
    store: WorkflowStore,
    *,
    force_interrupt_after_steps: int | None = None,
    step_pause: float = 0.0,
    model_caller: Callable[..., dict] | None = None,
) -> WorkflowRun:
    """执行完整循环：三个角色各自调用模型、调用工具 → 审阅可退回补充 → 程序自动验收 → 待人工确认。"""
    caller = model_caller or default_model_caller
    run.status = "running"
    run.started_at = time.time()
    run.current_role = "researcher"
    run._step_pause = float(step_pause or 0.0)
    add_event(
        run,
        "note",
        f"工作流开始。步数上限 {run.max_steps}，总时间上限 {run.max_seconds} 秒。"
        "材料研读、文稿撰写、核对审阅分别调用模型，并可调用 list_files、read_file。",
    )
    store.save(run)

    def maybe_force_interrupt() -> None:
        if force_interrupt_after_steps is not None and run.steps_used >= force_interrupt_after_steps:
            run.interrupt_requested = True

    try:
        bump_step(run, "检查材料清单")
        if not run.materials:
            run.status = "failed"
            run.stop_reason = "缺材料：还没有上传或选择会议材料"
            run.acceptance = {
                "passed": False,
                "checks": [
                    {"name": "必填项", "passed": False, "detail": "缺材料"},
                    {"name": "原文依据", "passed": False, "detail": "无原材料"},
                    {"name": "无编造无冲突", "passed": False, "detail": "无原材料，不能验收通过"},
                ],
                "summary": "缺材料，验收未通过",
                "at": _now_label(),
            }
            add_event(run, "acceptance", run.acceptance["summary"], acceptance=run.acceptance)
            store.save(run)
            return _finish(run, store)

        maybe_force_interrupt()
        _guard(run, store)

        # 程序先读一遍原文，供自动验收对照。角色自己还要用工具再读。
        bump_step(run, "读取选定材料，留作验收对照")
        source_text, details = read_material_texts(workspace, run.materials)
        run.source_text = source_text
        add_event(run, "tool", "read_file 完成", name="read_file", details=details)
        ok_reads = [d for d in details if d.get("ok")]
        if not ok_reads or not source_text.strip():
            run.status = "failed"
            run.stop_reason = "缺材料：选定文件读不到有效正文"
            run.acceptance = {
                "passed": False,
                "checks": [
                    {"name": "必填项", "passed": False, "detail": "材料无法读取"},
                    {"name": "原文依据", "passed": False, "detail": "无原材料"},
                    {"name": "无编造无冲突", "passed": False, "detail": "无原材料，不能验收通过"},
                ],
                "summary": "材料无法读取，验收未通过",
                "at": _now_label(),
            }
            add_event(run, "acceptance", run.acceptance["summary"], acceptance=run.acceptance)
            store.save(run)
            return _finish(run, store)

        supplement_rounds = 0
        pending_issues: list[str] | None = None
        research_handoff: dict = {}
        while True:
            maybe_force_interrupt()
            _guard(run, store)

            # 材料研读
            raw_research = run_role_agent(
                run,
                store,
                workspace,
                "researcher",
                researcher_task(run, pending_issues),
                caller,
                must_read=True,
            )
            research = normalize_research(raw_research, run.materials)
            research["conflicts"] = merge_conflicts(run.source_text, research)
            run.research = research
            research_handoff = {
                "materials": research["materials"],
                "topics": research["topics"],
                "conclusions": research["conclusions"],
                "action_items": research["action_items"],
                "source_quotes": research["source_quotes"],
                "gaps": research["gaps"],
                "conflicts": research["conflicts"],
                "meta": research.get("meta") or {},
            }
            record_handoff(
                run,
                "researcher",
                "writer",
                research_handoff,
                "研读完成，交接固定字段给撰写" if not pending_issues else "按审阅意见补充后，再次交接给撰写",
            )
            store.save(run)

            maybe_force_interrupt()
            _guard(run, store)

            # 文稿撰写
            raw_draft = run_role_agent(
                run,
                store,
                workspace,
                "writer",
                writer_task(run, research_handoff, pending_issues),
                caller,
                must_read=False,
            )
            minutes_md = str(raw_draft.get("minutes_md") or "").strip()
            todos_md = str(raw_draft.get("todos_md") or "").strip()
            if not minutes_md and not todos_md:
                raise ModelCallError("文稿撰写没有交出会议纪要和待办清单")
            draft = {
                "minutes_md": minutes_md,
                "todos_md": todos_md,
                "based_on": raw_draft.get("based_on") or "",
            }
            run.draft = draft
            record_handoff(
                run,
                "writer",
                "reviewer",
                {
                    "minutes_md": minutes_md,
                    "todos_md": todos_md,
                    "based_on": draft["based_on"],
                },
                "初稿完成，交核对审阅" if not pending_issues else "补充改写完成，再交核对审阅",
            )
            store.save(run)

            maybe_force_interrupt()
            _guard(run, store)

            # 核对审阅
            raw_review = run_role_agent(
                run,
                store,
                workspace,
                "reviewer",
                reviewer_task(run, research_handoff, draft),
                caller,
                must_read=True,
            )
            model_issues = [str(i).strip() for i in _as_list(raw_review.get("issues")) if str(i).strip()]
            model_ok = bool(raw_review.get("ok_to_accept")) and not model_issues
            program_issues = _program_review(research, minutes_md, todos_md, run.source_text)
            issues: list[str] = []
            for item in model_issues + program_issues:
                if item not in issues:
                    issues.append(item)
            conflicts = research.get("conflicts") or []
            review = {
                "issues": issues,
                "model_issues": model_issues,
                "program_issues": program_issues,
                "model_ok_to_accept": model_ok,
                "ok_to_accept": not issues,
                "notes": str(raw_review.get("notes") or ""),
                "supplement_round": supplement_rounds,
            }
            run.review = review
            add_event(
                run,
                "review",
                "核对审阅：" + ("没有发现问题" if not issues else f"发现 {len(issues)} 个问题：" + "；".join(issues)[:300]),
                review=review,
            )
            store.save(run)

            fixable = [i for i in issues if not i.startswith("材料信息冲突")]
            if issues and fixable and not conflicts and supplement_rounds < 2:
                supplement_rounds += 1
                pending_issues = issues
                record_handoff(
                    run,
                    "reviewer",
                    "researcher",
                    {"issues": issues, "notes": review["notes"], "round": supplement_rounds},
                    f"发现缺项或问题，交回补充（第 {supplement_rounds} 次）",
                )
                add_event(run, "note", "按审阅意见重新研读、改写，然后再审阅一次")
                store.save(run)
                continue

            if issues and conflicts:
                add_event(run, "note", "材料本身有信息冲突，补充不能替人选定说法，交给自动验收判定")
            elif issues and supplement_rounds >= 2:
                add_event(run, "note", "已补充 2 次仍有问题，交给自动验收判定")

            record_handoff(
                run,
                "reviewer",
                "acceptance",
                {"issues": issues, "ok_to_accept": not issues, "notes": review["notes"]},
                "审阅结束，交自动验收" if not issues else "仍有问题，交自动验收判定",
            )
            break

        maybe_force_interrupt()
        _guard(run, store)

        bump_step(run, "自动验收：程序检查必填项 / 原文依据 / 无编造无冲突")
        acceptance = accept_output(
            run.research,
            run.draft.get("minutes_md", ""),
            run.draft.get("todos_md", ""),
            run.source_text,
        )
        run.acceptance = acceptance
        add_event(run, "acceptance", acceptance["summary"], acceptance=acceptance)
        store.save(run)

        if not acceptance["passed"]:
            run.status = "failed"
            run.stop_reason = "自动验收未通过，不进入保存确认，也不会发送"
            add_event(run, "note", run.stop_reason)
            return _finish(run, store)

        run.pending_save = {
            "files": [
                {
                    "path": "会议纪要.md",
                    "content": run.draft.get("minutes_md", ""),
                    "label": "会议纪要",
                },
                {
                    "path": "待办清单.md",
                    "content": run.draft.get("todos_md", ""),
                    "label": "待办清单",
                },
            ],
            "message": "自动验收已通过。请确认是否保存到工作区。不会自动发送。",
        }
        run.status = "awaiting_confirmation"
        run.current_role = ""
        run.stop_reason = ""
        add_event(run, "note", "验收通过，等待人工确认保存")
        store.save(run)
        return run
    except LimitReached as exc:
        return _stop_for_limit(run, store, exc.reason)
    except ModelCallError as exc:
        return _fail_model(run, store, f"模型调用失败：{exc}。没有改用规则拼接。")
    except Exception as exc:  # noqa: BLE001
        run.status = "failed"
        run.stop_reason = f"工作流异常：{exc}"
        add_event(run, "error", run.stop_reason)
        store.save(run)
        return _finish(run, store)



def _finish(run: WorkflowRun, store: WorkflowStore) -> WorkflowRun:
    run.finished_at = time.time()
    run.current_role = ""
    store.save(run)
    return run


def _stop_for_limit(run: WorkflowRun, store: WorkflowStore, reason: str) -> WorkflowRun:
    run.status = "interrupted" if "中断" in reason else "failed"
    run.stop_reason = reason
    run.acceptance = run.acceptance or {
        "passed": False,
        "checks": [
            {"name": "必填项", "passed": False, "detail": reason},
            {"name": "原文依据", "passed": False, "detail": "未完成，不能验收通过"},
            {"name": "无编造无冲突", "passed": False, "detail": "未完成，不能验收通过"},
        ],
        "summary": f"未完成：{reason}",
        "at": _now_label(),
    }
    add_event(run, "note", f"停止：{reason}", acceptance=run.acceptance)
    add_event(run, "acceptance", run.acceptance["summary"], acceptance=run.acceptance)
    return _finish(run, store)


def confirm_save(run: WorkflowRun, workspace: Path, store: WorkflowStore, approve: bool) -> WorkflowRun:
    if run.status != "awaiting_confirmation":
        raise WorkflowError("当前不在等待确认保存的状态。")
    if not run.acceptance or not run.acceptance.get("passed"):
        raise WorkflowError("验收未通过，不能保存。")
    if not approve:
        run.status = "rejected"
        run.pending_save = None
        run.stop_reason = "你取消了保存"
        add_event(run, "note", "用户取消保存，文件未写入")
        return _finish(run, store)

    pending = run.pending_save or {}
    saved: list[str] = []
    for item in pending.get("files") or []:
        rel = str(item.get("path") or "").strip()
        content = str(item.get("content") or "")
        if not rel:
            continue
        target = tools.resolve(workspace, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        saved.append(tools.relative(workspace, target))
    run.saved_files = saved
    run.pending_save = None
    run.status = "saved"
    run.stop_reason = ""
    add_event(run, "note", "已保存：" + "、".join(saved) if saved else "没有文件被写入")
    return _finish(run, store)


def request_interrupt(run: WorkflowRun, store: WorkflowStore) -> WorkflowRun:
    run.interrupt_requested = True
    if run.status == "running":
        add_event(run, "note", "已收到中断请求，将在当前步骤后停止")
        store.save(run)
    elif run.status == "awaiting_confirmation":
        run.status = "interrupted"
        run.pending_save = None
        run.stop_reason = "任务已中断"
        run.acceptance = run.acceptance or {
            "passed": False,
            "checks": [],
            "summary": "任务已中断",
            "at": _now_label(),
        }
        add_event(run, "note", "在确认保存前中断，未写入文件")
        store.save(run)
        return _finish(run, store)
    return run


def create_run(materials: list[dict], title: str = "") -> WorkflowRun:
    return WorkflowRun(
        id=_new_id(),
        created_at=_now_label(),
        title=(title or "").strip() or "会议纪要与待办",
        materials=list(materials or []),
        max_steps=MAX_STEPS,
        max_seconds=MAX_SECONDS,
    )