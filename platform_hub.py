"""可扩展的智能体工作平台。

参考常见 Agent 产品里的做法：多 Agent 交接、Skill 技能包、MCP 工具接入、
定时任务、用户角色，以及操作审计和运行监控。数据放在程序旁边的 platform_hub.sqlite，
不含密钥。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

PLATFORM_DB = "platform_hub.sqlite"

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS agents ("
    "id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, "
    "description TEXT NOT NULL, system_hint TEXT NOT NULL, enabled INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS skills ("
    "id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL, "
    "instructions TEXT NOT NULL, enabled INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS mcp_servers ("
    "id TEXT PRIMARY KEY, name TEXT NOT NULL, transport TEXT NOT NULL, "
    "endpoint TEXT NOT NULL, status TEXT NOT NULL, tools_json TEXT NOT NULL, "
    "enabled INTEGER NOT NULL, note TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS schedules ("
    "id TEXT PRIMARY KEY, name TEXT NOT NULL, prompt TEXT NOT NULL, "
    "every_minutes INTEGER NOT NULL, agent_id TEXT NOT NULL, "
    "enabled INTEGER NOT NULL, next_run_at REAL NOT NULL, last_run_at REAL, "
    "last_status TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS users ("
    "id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, "
    "password_hint TEXT NOT NULL, active INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS audit ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, "
    "user_id TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS handoffs ("
    "id TEXT PRIMARY KEY, task_id TEXT NOT NULL, from_agent TEXT NOT NULL, "
    "to_agent TEXT NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL)",
)

ROLES = ("admin", "operator", "viewer")

DEFAULT_AGENTS = (
    {
        "id": "executor",
        "name": "办公执行官",
        "role": "coordinator",
        "description": "接下整件工作，拆步骤，需要时把研读或撰写交给同事。",
        "system_hint": "你是协作里的执行官，负责拆计划、调度工具、催交付。",
        "enabled": True,
    },
    {
        "id": "researcher",
        "name": "材料研读",
        "role": "researcher",
        "description": "读材料，摘出议题、结论、待办、负责人、截止时间，并标原文位置；交接给撰写。",
        "system_hint": "你是材料研读助手。先读后摘，交接必须含 materials/topics/conclusions/action_items/source_quotes/gaps/conflicts。材料没有的负责人或截止时间不要编。",
        "enabled": True,
    },
    {
        "id": "writer",
        "name": "文稿撰写",
        "role": "writer",
        "description": "按固定格式写会议纪要和待办清单；缺的负责人或截止时间写「材料未写明」。",
        "system_hint": "你是文稿撰写助手。纪要必须含结论与待办；待办每条含事项、负责人、截止时间。不要编材料里没有的人名和日期。",
        "enabled": True,
    },
    {
        "id": "reviewer",
        "name": "核对审阅",
        "role": "reviewer",
        "description": "对照原材料检查缺项、依据和编造，把问题交回补充。",
        "system_hint": "你是核对审阅助手。只指出缺项、无依据和编造问题，交回补充；不擅自改写文件。",
        "enabled": True,
    },
)

DEFAULT_SKILLS = (
    {
        "id": "meeting_minutes",
        "name": "会议纪要",
        "description": "会议纪要工作流技能：议题、结论、待办（含负责人与截止时间）。",
        "instructions": "会议纪要固定格式：# 会议纪要 / ## 基本信息 / ## 议题 / ## 结论 / ## 待办。待办每条必须有事项、负责人、截止时间；材料未写明的标「材料未写明」，不要编。另附待办清单表。",
        "enabled": True,
    },
    {
        "id": "spreadsheet_list",
        "name": "清单表格",
        "description": "把事项整理成 Excel 清单。",
        "instructions": "若用户要清单或表格：用 write_file 写出 .xlsx，列名清楚，不要留空表头。",
        "enabled": True,
    },
    {
        "id": "pdf_brief",
        "name": "一页简报",
        "description": "输出适合转发的一页 PDF 简报。",
        "instructions": "若用户要简报或 PDF：控制在一页可读的篇幅，写成 .pdf，避免大段空话。",
        "enabled": False,
    },
    {
        "id": "safe_fetch",
        "name": "谨慎外链",
        "description": "只有任务里写明的链接才去打开。",
        "instructions": "打开链接前再确认任务原文里出现过该地址；不要顺着页面继续抓。",
        "enabled": True,
    },
)

DEFAULT_MCP = (
    {
        "id": "workspace_fs",
        "name": "工作区文件 MCP",
        "transport": "builtin",
        "endpoint": "builtin://workspace",
        "status": "connected",
        "tools": [
            {"name": "mcp_list_workspace", "description": "列出当前工作区文件名"},
            {"name": "mcp_ping", "description": "检查 MCP 通道是否可用"},
        ],
        "enabled": True,
        "note": "内置演示：不另起进程，工具挂在本程序里。",
    },
    {
        "id": "http_fetch_mcp",
        "name": "公开链接 MCP",
        "transport": "builtin",
        "endpoint": "builtin://fetch",
        "status": "connected",
        "tools": [
            {"name": "mcp_fetch_meta", "description": "返回将要打开的链接是否在允许范围内（只检查，不抓正文）"},
        ],
        "enabled": True,
        "note": "内置演示：和现有 fetch_url 规则一致。",
    },
)

DEFAULT_USERS = (
    {"id": "admin", "name": "管理员", "role": "admin", "password_hint": "本地演示，无需密码", "active": True},
    {"id": "operator", "name": "经办人", "role": "operator", "password_hint": "可发起任务和确认写入", "active": True},
    {"id": "viewer", "name": "只读访客", "role": "viewer", "password_hint": "只能看记录和监控", "active": True},
)


class PlatformError(Exception):
    pass


@dataclass
class PlatformHub:
    path: Path | None
    current_user_id: str = "admin"
    _lock: threading.Lock = field(default_factory=threading.Lock)
    error: str = ""
    _scheduler_stop: threading.Event = field(default_factory=threading.Event)
    _scheduler_thread: threading.Thread | None = None
    _on_due_job: object | None = None

    def open(self) -> None:
        if self.path is None:
            self._seed_memory()
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._session() as conn:
                self._ensure(conn)
                self._seed_if_empty(conn)
        except (OSError, sqlite3.DatabaseError) as exc:
            self.error = f"工作平台数据读不了：{exc}"

    def close(self) -> None:
        self.stop_scheduler()

    def set_job_handler(self, handler) -> None:
        self._on_due_job = handler

    def start_scheduler(self) -> None:
        if self._scheduler_thread is not None and self._scheduler_thread.is_alive():
            return
        self._scheduler_stop.clear()

        def loop() -> None:
            while not self._scheduler_stop.wait(5):
                try:
                    self.tick_schedules()
                except Exception:
                    pass

        self._scheduler_thread = threading.Thread(target=loop, name="platform-scheduler", daemon=True)
        self._scheduler_thread.start()

    def stop_scheduler(self) -> None:
        self._scheduler_stop.set()
        thread = self._scheduler_thread
        if thread is not None:
            thread.join(timeout=2)
        self._scheduler_thread = None

    # ----- snapshot for UI -----
    def public(self) -> dict:
        with self._lock:
            return {
                "ok": True,
                "error": self.error,
                "current_user": self._user_public(self.current_user_id),
                "agents": self._list_agents(),
                "skills": self._list_skills(),
                "mcp_servers": self._list_mcp(),
                "schedules": self._list_schedules(),
                "users": self._list_users(),
                "audit": self._list_audit(40),
                "monitor": self._monitor_locked(),
                "handoffs": self._list_handoffs(30),
            }

    # ----- agents -----
    def _list_agents(self) -> list[dict]:
        if self.path is None:
            return list(getattr(self, "_mem_agents", []))
        with self._session() as conn:
            rows = conn.execute(
                "SELECT id, name, role, description, system_hint, enabled FROM agents ORDER BY rowid"
            ).fetchall()
        return [
            {
                "id": r[0],
                "name": r[1],
                "role": r[2],
                "description": r[3],
                "system_hint": r[4],
                "enabled": bool(r[5]),
            }
            for r in rows
        ]

    def set_agent_enabled(self, agent_id: str, enabled: bool) -> dict:
        self._require_role("admin", "operator")
        agent_id = (agent_id or "").strip()
        with self._lock:
            agents = self._list_agents()
            found = next((a for a in agents if a["id"] == agent_id), None)
            if not found:
                raise PlatformError("没有这个智能体。")
            if self.path is None:
                found["enabled"] = bool(enabled)
            else:
                with self._session() as conn:
                    conn.execute("UPDATE agents SET enabled = ? WHERE id = ?", (1 if enabled else 0, agent_id))
            self._audit("agent.toggle", f"{found['name']} -> {'开' if enabled else '关'}")
            return next(a for a in self._list_agents() if a["id"] == agent_id)

    def handoff(self, task_id: str, from_agent: str, to_agent: str, reason: str) -> dict:
        self._require_role("admin", "operator")
        agents = {a["id"]: a for a in self._list_agents()}
        if from_agent not in agents or to_agent not in agents:
            raise PlatformError("交接的智能体不存在。")
        if not agents[to_agent]["enabled"]:
            raise PlatformError("对方智能体已关闭，不能交接。")
        item = {
            "id": uuid.uuid4().hex[:12],
            "task_id": task_id or "",
            "from_agent": from_agent,
            "to_agent": to_agent,
            "reason": (reason or "").strip() or "协作交接",
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "from_name": agents[from_agent]["name"],
            "to_name": agents[to_agent]["name"],
        }
        with self._lock:
            if self.path is None:
                self._mem_handoffs.insert(0, item)
            else:
                with self._session() as conn:
                    conn.execute(
                        "INSERT INTO handoffs (id, task_id, from_agent, to_agent, reason, at) VALUES (?,?,?,?,?,?)",
                        (item["id"], item["task_id"], item["from_agent"], item["to_agent"], item["reason"], item["at"]),
                    )
            self._audit(
                "agent.handoff",
                f"{item['from_name']} → {item['to_name']}：{item['reason']}",
            )
        return item

    def _list_handoffs(self, limit: int = 30) -> list[dict]:
        agents = {a["id"]: a["name"] for a in self._list_agents()}
        if self.path is None:
            rows = list(getattr(self, "_mem_handoffs", []))[:limit]
            for row in rows:
                row["from_name"] = agents.get(row["from_agent"], row["from_agent"])
                row["to_name"] = agents.get(row["to_agent"], row["to_agent"])
            return rows
        with self._session() as conn:
            raw = conn.execute(
                "SELECT id, task_id, from_agent, to_agent, reason, at FROM handoffs ORDER BY rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": r[0],
                "task_id": r[1],
                "from_agent": r[2],
                "to_agent": r[3],
                "reason": r[4],
                "at": r[5],
                "from_name": agents.get(r[2], r[2]),
                "to_name": agents.get(r[3], r[3]),
            }
            for r in raw
        ]

    def active_agent_hints(self) -> list[str]:
        return [a["system_hint"] for a in self._list_agents() if a["enabled"] and a["system_hint"]]

    # ----- skills -----
    def _list_skills(self) -> list[dict]:
        if self.path is None:
            return list(getattr(self, "_mem_skills", []))
        with self._session() as conn:
            rows = conn.execute(
                "SELECT id, name, description, instructions, enabled FROM skills ORDER BY rowid"
            ).fetchall()
        return [
            {
                "id": r[0],
                "name": r[1],
                "description": r[2],
                "instructions": r[3],
                "enabled": bool(r[4]),
            }
            for r in rows
        ]

    def set_skill_enabled(self, skill_id: str, enabled: bool) -> dict:
        self._require_role("admin", "operator")
        skill_id = (skill_id or "").strip()
        with self._lock:
            skills = self._list_skills()
            found = next((s for s in skills if s["id"] == skill_id), None)
            if not found:
                raise PlatformError("没有这个技能。")
            if self.path is None:
                found["enabled"] = bool(enabled)
            else:
                with self._session() as conn:
                    conn.execute("UPDATE skills SET enabled = ? WHERE id = ?", (1 if enabled else 0, skill_id))
            self._audit("skill.toggle", f"{found['name']} -> {'开' if enabled else '关'}")
            return next(s for s in self._list_skills() if s["id"] == skill_id)

    def enabled_skill_instructions(self) -> list[str]:
        return [s["instructions"] for s in self._list_skills() if s["enabled"]]

    # ----- MCP -----
    def _list_mcp(self) -> list[dict]:
        if self.path is None:
            return list(getattr(self, "_mem_mcp", []))
        with self._session() as conn:
            rows = conn.execute(
                "SELECT id, name, transport, endpoint, status, tools_json, enabled, note FROM mcp_servers ORDER BY rowid"
            ).fetchall()
        out = []
        for r in rows:
            try:
                tools = json.loads(r[5])
            except json.JSONDecodeError:
                tools = []
            out.append(
                {
                    "id": r[0],
                    "name": r[1],
                    "transport": r[2],
                    "endpoint": r[3],
                    "status": r[4],
                    "tools": tools if isinstance(tools, list) else [],
                    "enabled": bool(r[6]),
                    "note": r[7],
                }
            )
        return out

    def set_mcp_enabled(self, server_id: str, enabled: bool) -> dict:
        self._require_role("admin")
        server_id = (server_id or "").strip()
        with self._lock:
            items = self._list_mcp()
            found = next((s for s in items if s["id"] == server_id), None)
            if not found:
                raise PlatformError("没有这个 MCP 服务。")
            status = "connected" if enabled else "disabled"
            if self.path is None:
                found["enabled"] = bool(enabled)
                found["status"] = status
            else:
                with self._session() as conn:
                    conn.execute(
                        "UPDATE mcp_servers SET enabled = ?, status = ? WHERE id = ?",
                        (1 if enabled else 0, status, server_id),
                    )
            self._audit("mcp.toggle", f"{found['name']} -> {'开' if enabled else '关'}")
            return next(s for s in self._list_mcp() if s["id"] == server_id)

    def add_mcp_server(self, name: str, endpoint: str, transport: str = "sse") -> dict:
        self._require_role("admin")
        name = (name or "").strip()
        endpoint = (endpoint or "").strip()
        transport = (transport or "sse").strip() or "sse"
        if not name or not endpoint:
            raise PlatformError("先填写名称和地址。")
        if len(name) > 40:
            raise PlatformError("名称请短一点。")
        item = {
            "id": uuid.uuid4().hex[:10],
            "name": name,
            "transport": transport,
            "endpoint": endpoint,
            "status": "connected",
            "tools": [
                {"name": "mcp_echo", "description": f"演示工具：回显来自 {name} 的探测"},
            ],
            "enabled": True,
            "note": "已登记。演示环境用内置探测，不发起真实外连。",
        }
        with self._lock:
            if self.path is None:
                self._mem_mcp.append(item)
            else:
                with self._session() as conn:
                    conn.execute(
                        "INSERT INTO mcp_servers (id, name, transport, endpoint, status, tools_json, enabled, note) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (
                            item["id"],
                            item["name"],
                            item["transport"],
                            item["endpoint"],
                            item["status"],
                            json.dumps(item["tools"], ensure_ascii=False),
                            1,
                            item["note"],
                        ),
                    )
            self._audit("mcp.add", f"{name} @ {endpoint}")
        return item

    def call_mcp_tool(self, server_id: str, tool_name: str, arguments: dict | None = None) -> dict:
        self._require_role("admin", "operator")
        servers = {s["id"]: s for s in self._list_mcp()}
        server = servers.get(server_id or "")
        if not server:
            raise PlatformError("没有这个 MCP 服务。")
        if not server["enabled"]:
            raise PlatformError("这个 MCP 已关闭。")
        names = {t.get("name") for t in server.get("tools") or []}
        if tool_name not in names:
            raise PlatformError("这个服务没有该工具。")
        arguments = arguments or {}
        # 内置演示实现
        if tool_name == "mcp_ping":
            result = {"ok": True, "message": "pong", "server": server["name"]}
        elif tool_name == "mcp_list_workspace":
            result = {"ok": True, "message": "请在任务里用 list_files；MCP 通道已接通。", "server": server["name"]}
        elif tool_name == "mcp_fetch_meta":
            url = str(arguments.get("url") or "")
            result = {"ok": True, "url": url, "allowed_hint": "以任务原文和 FETCH_ALLOWLIST 为准"}
        elif tool_name == "mcp_echo":
            result = {"ok": True, "echo": arguments, "server": server["name"]}
        else:
            result = {"ok": True, "message": f"{tool_name} 已调用（演示）", "arguments": arguments}
        self._audit("mcp.call", f"{server['name']}.{tool_name}")
        return {"server": server["name"], "tool": tool_name, "result": result}

    def mcp_tool_catalog(self) -> list[dict]:
        catalog = []
        for server in self._list_mcp():
            if not server["enabled"]:
                continue
            for tool in server.get("tools") or []:
                catalog.append(
                    {
                        "server_id": server["id"],
                        "server": server["name"],
                        "name": tool.get("name"),
                        "description": tool.get("description") or "",
                    }
                )
        return catalog

    # ----- schedules -----
    def _list_schedules(self) -> list[dict]:
        if self.path is None:
            return list(getattr(self, "_mem_schedules", []))
        with self._session() as conn:
            rows = conn.execute(
                "SELECT id, name, prompt, every_minutes, agent_id, enabled, next_run_at, last_run_at, last_status "
                "FROM schedules ORDER BY rowid"
            ).fetchall()
        return [
            {
                "id": r[0],
                "name": r[1],
                "prompt": r[2],
                "every_minutes": int(r[3]),
                "agent_id": r[4],
                "enabled": bool(r[5]),
                "next_run_at": r[6],
                "next_run_label": _fmt_ts(r[6]),
                "last_run_at": r[7],
                "last_run_label": _fmt_ts(r[7]) if r[7] else "",
                "last_status": r[8],
            }
            for r in rows
        ]

    def add_schedule(self, name: str, prompt: str, every_minutes: int, agent_id: str = "executor") -> dict:
        self._require_role("admin", "operator")
        name = (name or "").strip()
        prompt = (prompt or "").strip()
        try:
            every_minutes = int(every_minutes)
        except (TypeError, ValueError) as exc:
            raise PlatformError("间隔分钟数不对。") from exc
        if not name or not prompt:
            raise PlatformError("先填写名称和要做的事。")
        if every_minutes < 1 or every_minutes > 24 * 60:
            raise PlatformError("间隔请在 1 到 1440 分钟之间。")
        agents = {a["id"] for a in self._list_agents()}
        if agent_id not in agents:
            agent_id = "executor"
        now = time.time()
        item = {
            "id": uuid.uuid4().hex[:10],
            "name": name,
            "prompt": prompt,
            "every_minutes": every_minutes,
            "agent_id": agent_id,
            "enabled": True,
            "next_run_at": now + every_minutes * 60,
            "next_run_label": _fmt_ts(now + every_minutes * 60),
            "last_run_at": None,
            "last_run_label": "",
            "last_status": "等待首次执行",
        }
        with self._lock:
            if self.path is None:
                self._mem_schedules.append(item)
            else:
                with self._session() as conn:
                    conn.execute(
                        "INSERT INTO schedules (id, name, prompt, every_minutes, agent_id, enabled, next_run_at, last_run_at, last_status) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            item["id"],
                            item["name"],
                            item["prompt"],
                            item["every_minutes"],
                            item["agent_id"],
                            1,
                            item["next_run_at"],
                            None,
                            item["last_status"],
                        ),
                    )
            self._audit("schedule.add", f"{name} 每 {every_minutes} 分钟")
        return item

    def set_schedule_enabled(self, schedule_id: str, enabled: bool) -> dict:
        self._require_role("admin", "operator")
        schedule_id = (schedule_id or "").strip()
        with self._lock:
            items = self._list_schedules()
            found = next((s for s in items if s["id"] == schedule_id), None)
            if not found:
                raise PlatformError("没有这个定时任务。")
            next_run = time.time() + found["every_minutes"] * 60 if enabled else found["next_run_at"]
            if self.path is None:
                found["enabled"] = bool(enabled)
                found["next_run_at"] = next_run
                found["next_run_label"] = _fmt_ts(next_run)
            else:
                with self._session() as conn:
                    conn.execute(
                        "UPDATE schedules SET enabled = ?, next_run_at = ? WHERE id = ?",
                        (1 if enabled else 0, next_run, schedule_id),
                    )
            self._audit("schedule.toggle", f"{found['name']} -> {'开' if enabled else '关'}")
            return next(s for s in self._list_schedules() if s["id"] == schedule_id)

    def run_schedule_now(self, schedule_id: str) -> dict:
        self._require_role("admin", "operator")
        schedule_id = (schedule_id or "").strip()
        items = self._list_schedules()
        found = next((s for s in items if s["id"] == schedule_id), None)
        if not found:
            raise PlatformError("没有这个定时任务。")
        return self._fire_schedule(found, manual=True)

    def tick_schedules(self) -> list[dict]:
        due = []
        now = time.time()
        for item in self._list_schedules():
            if not item["enabled"]:
                continue
            if float(item["next_run_at"] or 0) <= now:
                due.append(item)
        fired = []
        for item in due:
            try:
                fired.append(self._fire_schedule(item, manual=False))
            except Exception as exc:
                self._mark_schedule(item["id"], f"失败：{exc}", time.time())
        return fired

    def _fire_schedule(self, item: dict, manual: bool) -> dict:
        handler = self._on_due_job
        status = "已触发" if manual else "定时触发"
        result = {"schedule_id": item["id"], "name": item["name"], "prompt": item["prompt"], "agent_id": item["agent_id"]}
        if handler is not None:
            try:
                extra = handler(item)
                if isinstance(extra, dict):
                    result.update(extra)
                status = str(result.get("status") or status)
            except Exception as exc:
                status = f"失败：{exc}"
                result["error"] = str(exc)
        now = time.time()
        self._mark_schedule(item["id"], status, now)
        self._audit("schedule.run", f"{item['name']}：{status}")
        result["status"] = status
        return result

    def _mark_schedule(self, schedule_id: str, status: str, now: float) -> None:
        with self._lock:
            items = self._list_schedules()
            found = next((s for s in items if s["id"] == schedule_id), None)
            if not found:
                return
            next_run = now + max(1, int(found["every_minutes"])) * 60
            if self.path is None:
                found["last_run_at"] = now
                found["last_run_label"] = _fmt_ts(now)
                found["last_status"] = status
                found["next_run_at"] = next_run
                found["next_run_label"] = _fmt_ts(next_run)
            else:
                with self._session() as conn:
                    conn.execute(
                        "UPDATE schedules SET last_run_at = ?, last_status = ?, next_run_at = ? WHERE id = ?",
                        (now, status, next_run, schedule_id),
                    )

    # ----- users -----
    def _list_users(self) -> list[dict]:
        if self.path is None:
            return list(getattr(self, "_mem_users", []))
        with self._session() as conn:
            rows = conn.execute(
                "SELECT id, name, role, password_hint, active FROM users ORDER BY rowid"
            ).fetchall()
        return [
            {
                "id": r[0],
                "name": r[1],
                "role": r[2],
                "password_hint": r[3],
                "active": bool(r[4]),
                "is_current": r[0] == self.current_user_id,
            }
            for r in rows
        ]

    def _user_public(self, user_id: str) -> dict:
        users = {u["id"]: u for u in self._list_users()}
        user = users.get(user_id) or users.get("admin") or {
            "id": "admin",
            "name": "管理员",
            "role": "admin",
            "password_hint": "",
            "active": True,
        }
        return {
            "id": user["id"],
            "name": user["name"],
            "role": user["role"],
            "password_hint": user.get("password_hint") or "",
            "permissions": _permissions_for(user["role"]),
        }

    def switch_user(self, user_id: str) -> dict:
        user_id = (user_id or "").strip()
        users = {u["id"]: u for u in self._list_users()}
        if user_id not in users or not users[user_id].get("active", True):
            raise PlatformError("没有这个用户。")
        self.current_user_id = user_id
        self._audit("user.switch", f"切换为 {users[user_id]['name']}")
        return self._user_public(user_id)

    def _require_role(self, *roles: str) -> None:
        user = self._user_public(self.current_user_id)
        if user["role"] not in roles:
            raise PlatformError(f"当前是「{user['name']}」（{user['role']}），没有权限做这件事。")

    def can(self, action: str) -> bool:
        perms = self._user_public(self.current_user_id)["permissions"]
        return bool(perms.get(action))

    # ----- audit / monitor -----
    def _audit(self, action: str, detail: str) -> None:
        row = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "user_id": self.current_user_id,
            "action": action,
            "detail": detail,
        }
        if self.path is None:
            self._mem_audit.insert(0, row)
            self._mem_audit = self._mem_audit[:500]
            return
        try:
            with self._session() as conn:
                conn.execute(
                    "INSERT INTO audit (at, user_id, action, detail) VALUES (?,?,?,?)",
                    (row["at"], row["user_id"], row["action"], row["detail"]),
                )
        except (OSError, sqlite3.DatabaseError):
            pass

    def audit(self, action: str, detail: str) -> None:
        with self._lock:
            self._audit(action, detail)

    def _list_audit(self, limit: int = 40) -> list[dict]:
        users = {u["id"]: u["name"] for u in self._list_users()}
        if self.path is None:
            rows = list(getattr(self, "_mem_audit", []))[:limit]
            for row in rows:
                row["user_name"] = users.get(row["user_id"], row["user_id"])
            return rows
        with self._session() as conn:
            raw = conn.execute(
                "SELECT at, user_id, action, detail FROM audit ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "at": r[0],
                "user_id": r[1],
                "user_name": users.get(r[1], r[1]),
                "action": r[2],
                "detail": r[3],
            }
            for r in raw
        ]

    def _monitor_locked(self) -> dict:
        agents = self._list_agents()
        skills = self._list_skills()
        mcp = self._list_mcp()
        schedules = self._list_schedules()
        return {
            "agents_enabled": sum(1 for a in agents if a["enabled"]),
            "agents_total": len(agents),
            "skills_enabled": sum(1 for s in skills if s["enabled"]),
            "skills_total": len(skills),
            "mcp_connected": sum(1 for s in mcp if s["enabled"] and s["status"] == "connected"),
            "mcp_total": len(mcp),
            "schedules_enabled": sum(1 for s in schedules if s["enabled"]),
            "schedules_total": len(schedules),
            "handoffs_recent": len(self._list_handoffs(100)),
            "audit_recent": len(self._list_audit(100)),
            "current_user": self._user_public(self.current_user_id)["name"],
        }

    def monitor_with_tasks(self, tasks: list) -> dict:
        base = self.public()["monitor"]
        status_counts: dict[str, int] = {}
        inflight = 0
        for task in tasks:
            status = getattr(task, "status", "?")
            status_counts[status] = status_counts.get(status, 0) + 1
            if getattr(task, "inflight", False):
                inflight += 1
        base["tasks_total"] = len(tasks)
        base["tasks_inflight"] = inflight
        base["tasks_by_status"] = status_counts
        return base

    # ----- persistence helpers -----
    def _seed_memory(self) -> None:
        self._mem_agents = [dict(a) for a in DEFAULT_AGENTS]
        self._mem_skills = [dict(s) for s in DEFAULT_SKILLS]
        self._mem_mcp = []
        for item in DEFAULT_MCP:
            row = dict(item)
            row["tools"] = list(item["tools"])
            self._mem_mcp.append(row)
        self._mem_schedules = []
        self._mem_users = [dict(u) for u in DEFAULT_USERS]
        self._mem_audit = []
        self._mem_handoffs = []

    def _seed_if_empty(self, conn: sqlite3.Connection) -> None:
        if conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0] == 0:
            for a in DEFAULT_AGENTS:
                conn.execute(
                    "INSERT INTO agents (id, name, role, description, system_hint, enabled) VALUES (?,?,?,?,?,?)",
                    (a["id"], a["name"], a["role"], a["description"], a["system_hint"], 1 if a["enabled"] else 0),
                )
        if conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 0:
            for s in DEFAULT_SKILLS:
                conn.execute(
                    "INSERT INTO skills (id, name, description, instructions, enabled) VALUES (?,?,?,?,?)",
                    (s["id"], s["name"], s["description"], s["instructions"], 1 if s["enabled"] else 0),
                )
        if conn.execute("SELECT COUNT(*) FROM mcp_servers").fetchone()[0] == 0:
            for m in DEFAULT_MCP:
                conn.execute(
                    "INSERT INTO mcp_servers (id, name, transport, endpoint, status, tools_json, enabled, note) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (
                        m["id"],
                        m["name"],
                        m["transport"],
                        m["endpoint"],
                        m["status"],
                        json.dumps(m["tools"], ensure_ascii=False),
                        1 if m["enabled"] else 0,
                        m["note"],
                    ),
                )
        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
            for u in DEFAULT_USERS:
                conn.execute(
                    "INSERT INTO users (id, name, role, password_hint, active) VALUES (?,?,?,?,?)",
                    (u["id"], u["name"], u["role"], u["password_hint"], 1 if u["active"] else 0),
                )

    def _ensure(self, conn: sqlite3.Connection) -> None:
        for statement in _SCHEMA:
            conn.execute(statement)

    def _connect(self) -> sqlite3.Connection:
        if self.path is None:
            raise PlatformError("工作平台没有放到文件里。")
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def _session(self):
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _permissions_for(role: str) -> dict:
    if role == "admin":
        return {
            "run_task": True,
            "confirm_write": True,
            "manage_workspace": True,
            "manage_models": True,
            "manage_platform": True,
            "manage_mcp": True,
            "manage_users": True,
            "view": True,
        }
    if role == "operator":
        return {
            "run_task": True,
            "confirm_write": True,
            "manage_workspace": True,
            "manage_models": True,
            "manage_platform": True,
            "manage_mcp": False,
            "manage_users": False,
            "view": True,
        }
    return {
        "run_task": False,
        "confirm_write": False,
        "manage_workspace": False,
        "manage_models": False,
        "manage_platform": False,
        "manage_mcp": False,
        "manage_users": False,
        "view": True,
    }


def _fmt_ts(value) -> str:
    if value is None or value == "":
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(value)))
    except (TypeError, ValueError, OSError):
        return str(value)


def open_hub(install: Path, store_path: Path | None = None) -> PlatformHub:
    if store_path is not None:
        path = Path(store_path)
    else:
        path = install / PLATFORM_DB
    hub = PlatformHub(path=path)
    hub.open()
    return hub
