"""增量写入和工作平台接口。"""

from __future__ import annotations

import json
import logging
import sqlite3
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as app_module
import platform_hub
import task_store


class TrackingClient:
    def __init__(self, client):
        self._client = client
        self._responses = []

    def get(self, *args, **kwargs):
        return self._remember(self._client.get(*args, **kwargs))

    def post(self, *args, **kwargs):
        return self._remember(self._client.post(*args, **kwargs))

    def _remember(self, response):
        self._responses.append(response)
        return response

    def close(self):
        while self._responses:
            response = self._responses.pop()
            closer = getattr(response, "close", None)
            if closer is None:
                continue
            try:
                closer()
            except Exception:
                pass


def cleanup_tmpdir(directory: tempfile.TemporaryDirectory) -> None:
    import gc

    last = None
    for attempt in range(20):
        gc.collect()
        try:
            directory.cleanup()
            return
        except OSError as exc:
            last = exc
            time.sleep(0.05 * (attempt + 1))
    if last is not None:
        raise last


class IncrementalStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "office_tasks.sqlite"
        self.store = task_store.TaskStore(self.path)

    def tearDown(self):
        cleanup_tmpdir(self.tmp)

    def _task_like(self, task_id: str, events: list[dict], status: str = "running"):
        class T:
            pass

        task = T()
        task.id = task_id
        task.api_key = "sk-secret-should-not-persist-123456"
        task.to_record = lambda: {
            "id": task_id,
            "title": "试",
            "text": "试一下",
            "model": "deepseek-flash",
            "base_url": "http://127.0.0.1:3000/v1",
            "temperature": 0.2,
            "status": status,
            "phase": "acting",
            "plan": ["一步"],
            "plan_index": 0,
            "events": events,
            "messages": [{"role": "system", "content": "x"}, {"role": "user", "content": "试一下"}],
            "user_texts": ["试一下"],
            "deliverables": [],
            "deliverable_roots": {},
            "error": None,
            "turns": 1,
            "created_at": "2026-12-12 12:00:00",
            "write_attempted": False,
            "tools_rejected": False,
            "seq": len(events),
            "workspace_path": "",
            "workspace_name": "默认",
            "allowlist": "",
            "model_timeout": 90,
            "agent_id": "executor",
        }
        return task

    def test_status_change_does_not_rewrite_unchanged_events(self):
        events = [
            {"id": 1, "kind": "user", "content": "你好", "at": "12:00:00"},
            {"id": 2, "kind": "assistant", "content": "收到", "at": "12:00:01"},
        ]
        task = self._task_like("t1", events, status="running")
        self.store.save_task(task)
        first_writes = self.store.event_write_count
        self.assertGreaterEqual(first_writes, 2)
        self.assertEqual(self.store.event_delete_all_count, 0)

        # 只改状态，事件内容不变
        task = self._task_like("t1", events, status="answered")
        self.store.save_task(task)
        self.assertEqual(self.store.event_write_count, first_writes)
        self.assertEqual(self.store.event_delete_all_count, 0)

        # 追加一条事件，只应多写这一条
        events2 = events + [{"id": 3, "kind": "note", "summary": "又一步", "at": "12:00:02"}]
        task = self._task_like("t1", events2, status="answered")
        self.store.save_task(task)
        self.assertEqual(self.store.event_write_count, first_writes + 1)

        # 改已有事件状态，只更新这一条
        events3 = [
            events2[0],
            {"id": 2, "kind": "assistant", "content": "收到", "at": "12:00:01", "edited": True},
            events2[2],
        ]
        task = self._task_like("t1", events3, status="answered")
        self.store.save_task(task)
        self.assertEqual(self.store.event_write_count, first_writes + 2)

        with sqlite3.connect(self.path) as conn:
            kinds = [row[0] for row in conn.execute("SELECT kind FROM events WHERE task_id='t1' ORDER BY seq")]
            payload = conn.execute("SELECT payload FROM tasks WHERE id='t1'").fetchone()[0]
        self.assertEqual(kinds, ["user", "assistant", "note"])
        self.assertNotIn("sk-secret", payload)
        self.assertNotIn("sk-secret", self.path.read_text(encoding="utf-8", errors="ignore"))

        records = self.store.load_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(len(records[0]["events"]), 3)
        self.assertEqual(records[0]["status"], "answered")

    def test_legacy_payload_with_embedded_events_still_loads(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        try:
            conn.executescript(
                "CREATE TABLE tasks (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload TEXT NOT NULL);"
                "CREATE TABLE events (task_id TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (task_id, seq));"
                "CREATE TABLE turns (task_id TEXT NOT NULL, seq INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, PRIMARY KEY (task_id, seq));"
            )
            record = {
                "id": "legacy",
                "title": "旧",
                "text": "旧任务",
                "status": "answered",
                "phase": "delivering",
                "plan": [],
                "plan_index": 0,
                "events": [{"id": 1, "kind": "user", "content": "旧任务"}],
                "messages": [{"role": "user", "content": "旧任务"}],
                "user_texts": ["旧任务"],
                "deliverables": [],
                "created_at": "2026-01-01 00:00:00",
                "seq": 1,
            }
            conn.execute(
                "INSERT INTO tasks (id, created_at, payload) VALUES (?,?,?)",
                ("legacy", record["created_at"], json.dumps(record, ensure_ascii=False)),
            )
            conn.commit()
        finally:
            conn.close()
        store = task_store.TaskStore(self.path)
        records = store.load_records()
        self.assertEqual(records[0]["id"], "legacy")
        self.assertEqual(records[0]["events"][0]["content"], "旧任务")


class PlatformApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.workspace = root / "ws"
        self.workspace.mkdir()
        self.flask = app_module.create_app(
            self.workspace,
            settings_path=root / "workspace_setting.json",
            store_path=root / "office_tasks.sqlite",
            models_path=root / "models.json",
        )
        self.client = TrackingClient(self.flask.test_client())
        logging.getLogger("workbuddy").setLevel(logging.CRITICAL)

    def tearDown(self):
        hub = self.flask.config.get("PLATFORM")
        if hub is not None:
            hub.close()
        self.client.close()
        cleanup_tmpdir(self.tmp)

    def test_platform_home_lists_six_areas(self):
        data = self.client.get("/api/platform").get_json()
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(len(data["agents"]), 4)
        self.assertGreaterEqual(len(data["skills"]), 3)
        self.assertGreaterEqual(len(data["mcp_servers"]), 2)
        self.assertEqual(data["current_user"]["role"], "admin")
        self.assertIn("agents_enabled", data["monitor"])
        self.assertIn("event_write_count", data["store_stats"])

    def test_skill_toggle_and_mcp_call(self):
        skill = self.client.post("/api/platform/skills/toggle", json={"id": "pdf_brief", "enabled": True})
        self.assertEqual(skill.status_code, 200, skill.get_data(as_text=True))
        self.assertTrue(skill.get_json()["skill"]["enabled"])
        ping = self.client.post(
            "/api/platform/mcp/call",
            json={"server_id": "workspace_fs", "tool": "mcp_ping", "arguments": {}},
        )
        self.assertEqual(ping.status_code, 200, ping.get_data(as_text=True))
        self.assertEqual(ping.get_json()["call"]["result"]["message"], "pong")

    def test_handoff_schedule_and_user_permission(self):
        handoff = self.client.post(
            "/api/platform/agents/handoff",
            json={
                "task_id": "demo",
                "from_agent": "executor",
                "to_agent": "writer",
                "reason": "交给撰写",
            },
        )
        self.assertEqual(handoff.status_code, 200, handoff.get_data(as_text=True))
        self.assertEqual(handoff.get_json()["handoff"]["to_agent"], "writer")

        created = self.client.post(
            "/api/platform/schedules",
            json={"name": "晨报", "prompt": "整理工作区示例", "every_minutes": 30, "agent_id": "executor"},
        )
        self.assertEqual(created.status_code, 200, created.get_data(as_text=True))
        schedule_id = created.get_json()["schedule"]["id"]
        with mock.patch.dict("os.environ", {"NEWAPI_API_KEY": ""}, clear=False):
            ran = self.client.post("/api/platform/schedules/run", json={"id": schedule_id})
        self.assertEqual(ran.status_code, 200, ran.get_data(as_text=True))
        self.assertIn("密钥", ran.get_json()["result"]["status"])
        self.assertFalse(ran.get_json()["result"]["task_created"])

        switched = self.client.post("/api/platform/users/switch", json={"id": "viewer"})
        self.assertEqual(switched.status_code, 200)
        blocked = self.client.post(
            "/api/tasks",
            json={"task": "只读不能发", "model": "deepseek-flash", "api_key": "sk-test-key", "base_url": "http://127.0.0.1:9/v1"},
        )
        self.assertEqual(blocked.status_code, 403)
        self.client.post("/api/platform/users/switch", json={"id": "admin"})


    def test_schedule_starts_task_when_local_key_exists(self):
        created = self.client.post(
            "/api/platform/schedules",
            json={"name": "有密钥", "prompt": "只回复收到，不要写文件", "every_minutes": 30, "agent_id": "executor"},
        )
        self.assertEqual(created.status_code, 200, created.get_data(as_text=True))
        schedule_id = created.get_json()["schedule"]["id"]
        with mock.patch.dict("os.environ", {"NEWAPI_API_KEY": "sk-test-local"}, clear=False):
            with mock.patch.object(app_module, "run_task", lambda task, confirm_timeout=600: None):
                ran = self.client.post("/api/platform/schedules/run", json={"id": schedule_id})
        self.assertEqual(ran.status_code, 200, ran.get_data(as_text=True))
        result = ran.get_json()["result"]
        self.assertEqual(result["status"], "已开始执行")
        self.assertTrue(result["task_created"])
        self.assertTrue(result.get("task_id"))
        listed = self.client.get("/api/tasks").get_json()["tasks"]
        self.assertTrue(any(item.get("id") == result["task_id"] for item in listed))

    def test_index_exposes_platform_nav(self):
        page = self.client.get("/").get_data(as_text=True)
        for label in ("多 Agent", "知识库", "技能", "MCP", "定时任务", "用户权限", "运行监控"):
            self.assertIn(label, page)


if __name__ == "__main__":
    unittest.main()
