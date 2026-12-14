"""对着本机假的 OpenAI 兼容接口，检查规划、工具、确认写入、报告、兜底和追问。"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as app_module
import launcher
import tools
import workspace_config
from agent_loop import parse_tool_payload

API_KEY = "sk-test-key"
FACT = "UNIQUE_FACT_周四中午前交出清单"
TERMINAL = {"delivered", "answered", "no_file", "cancelled", "error"}


class TrackingClient:
    """记住测试客户端的响应，结束时关掉，避免 Windows 上文件句柄占着临时目录。"""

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


def _join_tasks(flask_app) -> None:
    for task in list(flask_app.config["TASKS"].values()):
        if task.thread is not None:
            task.thread.join(timeout=3)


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


def completion(content=None, tool_calls=None):
    message = {"role": "assistant", "content": content}
    finish = "stop"
    if tool_calls:
        message["tool_calls"] = tool_calls
        if content is None:
            message["content"] = None
        finish = "tool_calls"
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "deepseek-flash",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def tool_call(call_id, name, arguments):
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments, ensure_ascii=False)
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


class ScriptedGateway:
    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        self.release = threading.Event()
        self.release.set()
        self.entered = threading.Event()
        handler = self._handler()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.02)

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    def _handler(self):
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except json.JSONDecodeError:
                    body = {"_raw": raw.decode("utf-8", "replace")}
                gateway.requests.append(body)
                gateway.entered.set()
                if not gateway.release.wait(20):
                    self._send(500, {"error": {"message": "gateway paused", "type": "server_error"}})
                    return
                if not gateway.script:
                    self._send(500, {"error": {"message": "script ended", "type": "server_error"}})
                    return
                step = gateway.script.pop(0)
                if isinstance(step, tuple):
                    code, payload = step
                else:
                    code, payload = 200, step
                self._send(code, payload)

            def _send(self, code, payload):
                data = json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, fmt, *args):
                return

        return Handler

    def close(self):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


class AgentCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self.gateway = ScriptedGateway([])
        self.flask = app_module.create_app(self.workspace)
        self.flask.config["CONFIRM_TIMEOUT"] = 5
        self.flask.config["MODEL_TIMEOUT"] = 5
        self.client = TrackingClient(self.flask.test_client())
        logging.getLogger("workbuddy").setLevel(logging.CRITICAL)

    def tearDown(self):
        self.gateway.release.set()
        deadline = time.time() + 2
        while time.time() < deadline:
            busy = False
            for task in list(self.flask.config["TASKS"].values()):
                with task.lock:
                    if task.status == "awaiting_confirmation" and task.confirm_result is None:
                        task.confirm_result = {"approved": False, "also_docx": False}
                        task.confirm_event.set()
                    if task.inflight or task.status in {"running", "awaiting_confirmation"}:
                        busy = True
            if not busy:
                break
            time.sleep(0.05)
        for task in self.flask.config["TASKS"].values():
            if task.thread is not None:
                task.thread.join(timeout=6)
        self.client.close()
        self.gateway.close()
        cleanup_tmpdir(self.tmp)

    def start(self, text, **extra):
        payload = {
            "task": text,
            "model": "deepseek-flash",
            "base_url": self.gateway.base_url,
            "api_key": API_KEY,
        }
        payload.update(extra)
        response = self.client.post("/api/tasks", json=payload)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        body = response.get_data(as_text=True)
        self.assertNotIn(API_KEY, body)
        return response.get_json()["task"]["id"]

    def poll(self, task_id, status):
        last = None
        for _ in range(200):
            response = self.client.get(f"/api/tasks/{task_id}")
            self.assertEqual(response.status_code, 200)
            last = response.get_json()["task"]
            self.assertNotIn(API_KEY, response.get_data(as_text=True))
            if last["status"] == status and (status not in TERMINAL or not last.get("inflight")):
                return last
            if status != "error" and last["status"] == "error":
                self.fail(json.dumps(last["error"], ensure_ascii=False) + " events=" + json.dumps(last["events"], ensure_ascii=False)[:1500])
            time.sleep(0.03)
        self.fail("timeout waiting for " + status + " last=" + json.dumps(last, ensure_ascii=False)[:1500])

    def confirm(self, task_id, approved=True, also_docx=False):
        response = self.client.post(
            f"/api/tasks/{task_id}/confirm",
            json={"approved": approved, "also_docx": also_docx},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))


class NativeLoopTests(AgentCase):
    def test_plan_read_confirm_and_report(self):
        (self.workspace / "notes.txt").write_text(f"会议里说：{FACT}\n", encoding="utf-8")
        report = "# 会议纪要\n\n" + FACT + "\n\n下一步按记录执行，不补充新的数字。\n"
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_plan", "set_plan", {"steps": ["读会议记录", "写一页说明"]})]),
            completion(tool_calls=[tool_call("call_read", "read_file", {"path": "notes.txt"})]),
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "会议纪要.md", "content": report})]),
            completion(content="说明已写入 会议纪要.md。"),
        ]
        task_id = self.start("请根据 notes.txt 写一份会议纪要，保存为会议纪要.md")
        waiting = self.poll(task_id, "awaiting_confirmation")
        self.assertEqual(waiting["phase"], "delivering")
        self.assertEqual(waiting["plan"], ["读会议记录", "写一页说明"])
        self.assertNotEqual(waiting["status_label"], "已交付")
        self.assertEqual(waiting["status_label"], "等待你确认写入")
        self.assertFalse((self.workspace / "会议纪要.md").exists())
        self.assertFalse(waiting["pending_write"]["overwrite"])
        self.assertEqual(waiting["pending_write"]["content"], report)
        self.assertEqual(waiting["pending_write"]["preview"], report)
        self.assertFalse(waiting["pending_write"]["truncated"])
        self.assertEqual(
            {item["path"]: item["action"] for item in waiting["pending_write"]["files"] if not item.get("optional")},
            {"会议纪要.md": "create"},
        )
        self.assertIn("会议纪要.md", waiting["pending_write"]["path"])
        self.assertTrue(any(item.get("name") == "read_file" and item.get("status") == "done" for item in waiting["events"]))
        self.assertTrue(any(FACT in json.dumps(body, ensure_ascii=False) for body in self.gateway.requests))
        self.assertTrue(self.gateway.requests[0].get("tools"))

        self.confirm(task_id, approved=True, also_docx=False)
        done = self.poll(task_id, "delivered")
        self.assertEqual(done["status_label"], "已交付")
        self.assertEqual((self.workspace / "会议纪要.md").read_bytes(), report.encode("utf-8"))
        self.assertEqual(done["preview"]["content"], report)
        self.assertEqual(done["preview"]["name"], "会议纪要.md")
        saved = self.client.get(f"/api/tasks/{task_id}/download/会议纪要.md")
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.data.decode("utf-8"), report)
        missing = self.client.get(f"/api/tasks/{task_id}/download/notes.txt")
        self.assertEqual(missing.status_code, 404)
        roles = [item.get("role") for body in self.gateway.requests for item in body.get("messages", [])]
        self.assertIn("tool", roles)
        finals = [item.get("content") for item in done["events"] if item["kind"] == "assistant"]
        self.assertIn("说明已写入 会议纪要.md。", finals)

    def test_reject_does_not_write(self):
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_plan", "set_plan", {"steps": ["写文件"]})]),
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "会议纪要.md", "content": "# 不该出现\n"})]),
            completion(content="好的，没有写入。"),
        ]
        task_id = self.start("写一份纪要")
        self.poll(task_id, "awaiting_confirmation")
        self.confirm(task_id, approved=False)
        done = self.poll(task_id, "no_file")
        self.assertEqual(done["status_label"], "未生成文件")
        self.assertNotEqual(done["status_label"], "已交付")
        self.assertFalse((self.workspace / "会议纪要.md").exists())
        self.assertTrue(any(item.get("status") == "rejected" for item in done["events"]))
        self.assertTrue(any(item.get("content") == "好的，没有写入。" for item in done["events"]))

    def test_overwrite_waits_for_confirm(self):
        target = self.workspace / "notes.txt"
        target.write_text("旧内容", encoding="utf-8")
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "notes.txt", "content": "新内容"})]),
            completion(content="已覆盖。"),
        ]
        task_id = self.start("把 notes.txt 改掉")
        waiting = self.poll(task_id, "awaiting_confirmation")
        self.assertTrue(waiting["pending_write"]["overwrite"])
        self.assertEqual(
            {item["path"]: item["action"] for item in waiting["pending_write"]["files"] if not item.get("optional")},
            {"notes.txt": "overwrite"},
        )
        self.assertEqual(target.read_bytes(), "旧内容".encode("utf-8"))
        self.confirm(task_id, approved=True)
        saved = self.poll(task_id, "delivered")
        self.assertEqual(saved["status_label"], "已交付")
        self.assertEqual(target.read_bytes(), "新内容".encode("utf-8"))
        self.assertEqual(target.read_bytes().decode("utf-8"), waiting["pending_write"]["content"])

    def test_docx_export_after_confirm(self):
        content = "# 会议纪要\n\n- 周四前交出清单\n"
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "会议纪要.md", "content": content})]),
            completion(content="两份都好了。"),
        ]
        task_id = self.start("写纪要并导出")
        self.poll(task_id, "awaiting_confirmation")
        self.confirm(task_id, approved=True, also_docx=True)
        done = self.poll(task_id, "delivered")
        self.assertEqual(done["status_label"], "已交付")
        names = [item["name"] for item in done["deliverables"]]
        self.assertIn("会议纪要.md", names)
        self.assertIn("会议纪要.docx", names)
        with zipfile.ZipFile(self.workspace / "会议纪要.docx") as package:
            xml = package.read("word/document.xml").decode("utf-8")
        self.assertIn("会议纪要", xml)
        self.assertIn("周四前交出清单", xml)
        downloaded = self.client.get(f"/api/tasks/{task_id}/download/{'会议纪要.docx'}")
        self.assertEqual(downloaded.status_code, 200)
        self.assertTrue(downloaded.data.startswith(b"PK"))

    def test_path_escape_is_refused_and_reported_back(self):
        outside = self.workspace.parent / "outside-from-agent.txt"
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "../outside-from-agent.txt", "content": "no"})]),
            completion(content="没有写到外面。"),
        ]
        task_id = self.start("写到上级目录")
        done = self.poll(task_id, "no_file")
        self.assertEqual(done["status_label"], "未生成文件")
        self.assertFalse(outside.exists())
        self.assertTrue(any("工作区" in (item.get("summary") or "") for item in done["events"]))
        blob = json.dumps(self.gateway.requests, ensure_ascii=False)
        self.assertIn("工作区", blob)

    def test_unlisted_fetch_does_not_resolve(self):
        real = socket.getaddrinfo

        def guard(host, *args, **kwargs):
            if host == "evil.example":
                raise AssertionError("不应该去解析这个域名")
            return real(host, *args, **kwargs)

        self.gateway.script = [
            completion(tool_calls=[tool_call("call_fetch", "fetch_url", {"url": "http://evil.example/secret"})]),
            completion(content="没有打开。"),
        ]
        with mock.patch("tools.socket.getaddrinfo", guard):
            task_id = self.start("帮我看一下网上的资料")
            done = self.poll(task_id, "answered")
        self.assertEqual(done["status_label"], "已回答")
        self.assertTrue(any("不在本次任务" in (item.get("summary") or "") for item in done["events"]))

    def test_followup_stays_on_the_same_task(self):
        (self.workspace / "notes.txt").write_text(FACT, encoding="utf-8")
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_read", "read_file", {"path": "notes.txt"})]),
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "报告.md", "content": "# 报告\n\n初稿\n"})]),
            completion(content="初稿写好了。"),
            completion(tool_calls=[tool_call("call_write2", "write_file", {"path": "报告.md", "content": "# 修订版\n\n改过了\n"})]),
            completion(content="标题已改成修订版。"),
        ]
        task_id = self.start("读取 notes.txt 写一份报告")
        self.poll(task_id, "awaiting_confirmation")
        self.confirm(task_id, approved=True)
        self.poll(task_id, "delivered")
        response = self.client.post(
            f"/api/tasks/{task_id}/followup",
            json={"message": "把标题改成修订版", "model": "glm-4", "api_key": API_KEY, "base_url": self.gateway.base_url},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["task"]["id"], task_id)
        waiting = self.poll(task_id, "awaiting_confirmation")
        self.assertEqual(waiting["status_label"], "等待你确认写入")
        self.assertNotEqual(waiting["status_label"], "已交付")
        self.confirm(task_id, approved=True)
        done = self.poll(task_id, "delivered")
        self.assertEqual(done["status_label"], "已交付")
        self.assertEqual(done["turns"], 2)
        self.assertEqual(done["model"], "glm-4")
        self.assertEqual((self.workspace / "报告.md").read_bytes(), "# 修订版\n\n改过了\n".encode("utf-8"))
        listed = self.client.get("/api/tasks").get_json()["tasks"]
        self.assertEqual([item["id"] for item in listed], [task_id])
        history = json.dumps(self.gateway.requests[-1]["messages"], ensure_ascii=False)
        self.assertIn("读取 notes.txt 写一份报告", history)
        self.assertIn("把标题改成修订版", history)
        self.assertIn(FACT, history)

    def test_confirmed_save_matches_full_preview(self):
        raw = ("甲" * 2500) + "\r\n结尾UNIQUE\r\n"
        normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
        self.assertGreater(len(normalized), 2000)
        self.assertNotEqual(raw, normalized)
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "子目录/纪要.md", "content": raw})]),
            completion(content="已保存。"),
        ]
        task_id = self.start("写一份比较长的纪要")
        waiting = self.poll(task_id, "awaiting_confirmation")
        pending = waiting["pending_write"]
        self.assertEqual(pending["content"], normalized)
        self.assertEqual(pending["preview"], normalized)
        self.assertNotIn("\r", pending["content"])
        self.assertFalse(pending["truncated"])
        self.assertEqual(pending["chars"], len(normalized))
        listed = {item["path"]: item["action"] for item in pending["files"]}
        self.assertEqual(listed["子目录/纪要.md"], "create")
        self.assertEqual(listed["子目录/纪要.docx"], "create")
        self.assertTrue(any(item.get("optional") and item["path"] == "子目录/纪要.docx" for item in pending["files"]))
        self.assertEqual(waiting["status_label"], "等待你确认写入")
        self.confirm(task_id, approved=True, also_docx=False)
        done = self.poll(task_id, "delivered")
        self.assertEqual(done["status_label"], "已交付")
        saved = (self.workspace / "子目录" / "纪要.md").read_bytes()
        self.assertEqual(saved, normalized.encode("utf-8"))
        self.assertEqual(saved.decode("utf-8"), pending["content"])
        self.assertFalse((self.workspace / "子目录" / "纪要.docx").exists())

    def test_status_is_answered_when_nothing_is_written(self):
        self.gateway.script = [completion(content="只回答这个问题，不写文件。")]
        task_id = self.start("今天需要写文件吗")
        done = self.poll(task_id, "answered")
        self.assertEqual(done["status_label"], "已回答")
        self.assertEqual(done["deliverables"], [])
        self.assertNotEqual(done["status"], "delivered")

    def test_second_followup_is_rejected_while_one_is_running(self):
        self.gateway.script = [completion(content="先回答。")]
        task_id = self.start("先做一件小事")
        self.poll(task_id, "answered")
        self.gateway.release.clear()
        self.gateway.entered.clear()
        self.gateway.script = [completion(content="追问的回复。")]
        first = self.client.post(
            f"/api/tasks/{task_id}/followup",
            json={"message": "第一句追问", "api_key": API_KEY, "base_url": self.gateway.base_url},
        )
        self.assertEqual(first.status_code, 200, first.get_data(as_text=True))
        self.assertTrue(self.gateway.entered.wait(3))
        second = self.client.post(
            f"/api/tasks/{task_id}/followup",
            json={"message": "第二句追问", "api_key": API_KEY, "base_url": self.gateway.base_url},
        )
        self.assertEqual(second.status_code, 409, second.get_data(as_text=True))
        self.assertIn("没有开始", second.get_json()["error"])
        self.assertIn("取消", second.get_json()["error"])
        midway = self.client.get(f"/api/tasks/{task_id}").get_json()["task"]
        self.assertEqual(
            [item.get("content") for item in midway["events"] if item["kind"] == "user"],
            ["先做一件小事", "第一句追问"],
        )
        calls_while_busy = len(self.gateway.requests)
        self.gateway.release.set()
        done = self.poll(task_id, "answered")
        self.assertEqual(done["turns"], 2)
        self.assertEqual(done["status_label"], "已回答")
        self.assertIn("追问的回复。", [item.get("content") for item in done["events"] if item["kind"] == "assistant"])
        self.assertNotIn("第二句追问", [item.get("content") for item in done["events"] if item["kind"] == "user"])
        self.assertEqual(len(self.gateway.requests), calls_while_busy)

    def test_cancel_while_waiting_does_not_write(self):
        content = "# 不该保存\n\n正文\n"
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "会议纪要.md", "content": content})]),
            completion(content="这句不应该再被请求。"),
        ]
        task_id = self.start("写一份纪要")
        waiting = self.poll(task_id, "awaiting_confirmation")
        self.assertEqual(waiting["pending_write"]["content"], content)
        early = self.client.post(
            f"/api/tasks/{task_id}/followup",
            json={"message": "先别写，我还有一句", "api_key": API_KEY, "base_url": self.gateway.base_url},
        )
        self.assertEqual(early.status_code, 409, early.get_data(as_text=True))
        self.assertIn("确认", early.get_json()["error"])
        self.assertEqual(self.client.get(f"/api/tasks/{task_id}").get_json()["task"]["status"], "awaiting_confirmation")
        calls_before = len(self.gateway.requests)
        response = self.client.post(f"/api/tasks/{task_id}/cancel", json={})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["task"]["status_label"], "已取消")
        done = self.poll(task_id, "cancelled")
        self.assertEqual(done["status_label"], "已取消")
        self.assertNotEqual(done["status_label"], "已交付")
        self.assertEqual(done["deliverables"], [])
        self.assertFalse((self.workspace / "会议纪要.md").exists())
        self.assertEqual(len(self.gateway.requests), calls_before)
        self.assertTrue(any("已取消" in (item.get("summary") or "") for item in done["events"]))
        again = self.client.post(f"/api/tasks/{task_id}/cancel", json={})
        self.assertEqual(again.status_code, 409, again.get_data(as_text=True))
        self.assertFalse((self.workspace / "会议纪要.md").exists())

    def test_cancel_during_run_does_not_write(self):
        self.gateway.script = [completion(content="先回答。")]
        task_id = self.start("先问一句")
        self.poll(task_id, "answered")
        self.gateway.release.clear()
        self.gateway.entered.clear()
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "迟到.md", "content": "# 不该出现\n"})]),
            completion(content="写了。"),
        ]
        follow = self.client.post(
            f"/api/tasks/{task_id}/followup",
            json={"message": "现在把文件写出来", "api_key": API_KEY, "base_url": self.gateway.base_url},
        )
        self.assertEqual(follow.status_code, 200, follow.get_data(as_text=True))
        self.assertTrue(self.gateway.entered.wait(3))
        cancelled = self.client.post(f"/api/tasks/{task_id}/cancel", json={})
        self.assertEqual(cancelled.status_code, 200, cancelled.get_data(as_text=True))
        self.gateway.release.set()
        done = self.poll(task_id, "cancelled")
        self.assertEqual(done["status_label"], "已取消")
        self.assertFalse((self.workspace / "迟到.md").exists())
        self.assertEqual(done["deliverables"], [])
        self.assertNotIn("写了。", [item.get("content") for item in done["events"] if item["kind"] == "assistant"])

    def test_demo_read_minutes_confirm_download_followup(self):
        sample_path = ROOT / "workspace" / "示例-会议记录.txt"
        sample = sample_path.read_text(encoding="utf-8")
        self.assertIn("周四中午前", sample)
        (self.workspace / "示例-会议记录.txt").write_text(sample, encoding="utf-8", newline="\n")
        minutes = (
            "# 会议纪要\n\n"
            "读者：客户运维负责人。\n\n"
            "## 现象\n\n"
            "上月专线工单平均处理时长 6.4 小时，目标是 4 小时。计费话单里仍有少量负金额，集中在漫游出访。\n\n"
            "## 下一步\n\n"
            "周四中午前交出超时工单清单。负金额只抽样核对，不写客户号码。\n"
        )
        revised = (
            "# 会议纪要\n\n"
            "读者：客户运维负责人。\n\n"
            "## 现象\n\n"
            "上月专线工单平均处理时长 6.4 小时，目标是 4 小时。\n\n"
            "## 约定\n\n"
            "- 周四中午前交出超时工单清单。\n"
            "- 负金额只抽样核对，不写客户号码。\n"
            "- 说明不写内部系统名。\n"
        )
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_plan", "set_plan", {"steps": ["读取会议记录", "整理成一页纪要", "等确认后保存"]})]),
            completion(tool_calls=[tool_call("call_read", "read_file", {"path": "示例-会议记录.txt"})]),
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "会议纪要.md", "content": minutes})]),
            completion(content="纪要已写入 会议纪要.md。"),
            completion(tool_calls=[tool_call("call_revise", "write_file", {"path": "会议纪要.md", "content": revised})]),
            completion(content="已把约定单独写成一节。"),
        ]
        task_id = self.start(
            "读工作区里的示例-会议记录.txt，整理成一份给客户运维负责人的一页说明，保存为会议纪要.md。"
            "不要写内部系统名，也不要编造记录里没有的数字。"
        )
        waiting = self.poll(task_id, "awaiting_confirmation")
        self.assertEqual(waiting["plan"], ["读取会议记录", "整理成一页纪要", "等确认后保存"])
        self.assertEqual(waiting["status_label"], "等待你确认写入")
        self.assertNotEqual(waiting["status_label"], "已交付")
        pending = waiting["pending_write"]
        self.assertEqual(pending["content"], minutes)
        self.assertEqual(pending["preview"], minutes)
        self.assertEqual(
            {item["path"]: item["action"] for item in pending["files"] if not item.get("optional")},
            {"会议纪要.md": "create"},
        )
        self.assertFalse((self.workspace / "会议纪要.md").exists())
        self.assertIn("周四中午前", json.dumps(self.gateway.requests, ensure_ascii=False))
        self.confirm(task_id, approved=True, also_docx=False)
        saved = self.poll(task_id, "delivered")
        self.assertEqual(saved["status_label"], "已交付")
        self.assertEqual((self.workspace / "会议纪要.md").read_bytes(), minutes.encode("utf-8"))
        downloaded = self.client.get(f"/api/tasks/{task_id}/download/会议纪要.md")
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.data, minutes.encode("utf-8"))

        follow = self.client.post(
            f"/api/tasks/{task_id}/followup",
            json={"message": "把约定单独写成一节", "api_key": API_KEY, "base_url": self.gateway.base_url},
        )
        self.assertEqual(follow.status_code, 200, follow.get_data(as_text=True))
        waiting_again = self.poll(task_id, "awaiting_confirmation")
        self.assertEqual(waiting_again["status_label"], "等待你确认写入")
        pending_again = waiting_again["pending_write"]
        self.assertEqual(pending_again["content"], revised)
        self.assertEqual(
            {item["path"]: item["action"] for item in pending_again["files"] if not item.get("optional")},
            {"会议纪要.md": "overwrite"},
        )
        self.assertEqual((self.workspace / "会议纪要.md").read_bytes(), minutes.encode("utf-8"))
        self.confirm(task_id, approved=True, also_docx=False)
        revised_done = self.poll(task_id, "delivered")
        self.assertEqual(revised_done["status_label"], "已交付")
        self.assertEqual((self.workspace / "会议纪要.md").read_bytes(), revised.encode("utf-8"))
        downloaded_again = self.client.get(f"/api/tasks/{task_id}/download/会议纪要.md")
        self.assertEqual(downloaded_again.status_code, 200)
        self.assertEqual(downloaded_again.data, revised.encode("utf-8"))
        self.assertIn("## 约定", revised_done["preview"]["content"])

    def test_workspace_change_rejected_while_waiting(self):
        content = "# 保持\n\n甲\n"
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "会议纪要.md", "content": content})]),
            completion(content="写好了。"),
        ]
        task_id = self.start("写纪要")
        waiting = self.poll(task_id, "awaiting_confirmation")
        self.assertEqual(waiting["pending_write"]["content"], content)
        other = self.workspace / "elsewhere"
        response = self.client.post("/api/workspace", json={"path": str(other)})
        self.assertEqual(response.status_code, 409, response.get_data(as_text=True))
        self.assertIn("没有改", response.get_json()["error"])
        self.assertFalse(other.exists())
        current = self.client.get("/api/workspace").get_json()
        self.assertEqual(Path(current["workspace"]), self.workspace.resolve())
        self.confirm(task_id, approved=True, also_docx=False)
        done = self.poll(task_id, "delivered")
        self.assertEqual(done["status_label"], "已交付")
        self.assertEqual((self.workspace / "会议纪要.md").read_bytes(), content.encode("utf-8"))
        self.assertEqual(done["preview"]["content"], content)
        saved = self.client.get(f"/api/tasks/{task_id}/download/会议纪要.md")
        self.assertEqual(saved.data, content.encode("utf-8"))

    def test_workspace_change_rejected_while_running(self):
        self.gateway.script = [completion(content="先回答。")]
        task_id = self.start("先问一句")
        self.poll(task_id, "answered")
        self.gateway.release.clear()
        self.gateway.entered.clear()
        self.gateway.script = [completion(content="还在说。")]
        follow = self.client.post(
            f"/api/tasks/{task_id}/followup",
            json={"message": "继续说", "api_key": API_KEY, "base_url": self.gateway.base_url},
        )
        self.assertEqual(follow.status_code, 200, follow.get_data(as_text=True))
        self.assertTrue(self.gateway.entered.wait(3))
        other = self.workspace / "running-elsewhere"
        response = self.client.post("/api/workspace", json={"path": str(other)})
        self.assertEqual(response.status_code, 409, response.get_data(as_text=True))
        self.assertFalse(other.exists())
        self.gateway.release.set()
        done = self.poll(task_id, "answered")
        self.assertEqual(done["status_label"], "已回答")

    def test_confirmed_write_stays_in_the_folder_that_was_shown(self):
        content = "甲\n乙\n"
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "落点.md", "content": content})]),
            completion(content="已保存。"),
        ]
        task_id = self.start("写一份短纪要")
        waiting = self.poll(task_id, "awaiting_confirmation")
        shown = Path(waiting["pending_write"]["workspace"])
        self.assertEqual(shown, self.workspace.resolve())
        self.assertEqual(waiting["pending_write"]["content"], content)
        other = self.workspace / "sneaky"
        other.mkdir()
        self.flask.config["WORKSPACE_STATE"].set(other)
        self.confirm(task_id, approved=True, also_docx=False)
        done = self.poll(task_id, "delivered")
        self.assertEqual(done["status_label"], "已交付")
        self.assertEqual((shown / "落点.md").read_bytes(), content.encode("utf-8"))
        self.assertFalse((other / "落点.md").exists())
        saved = self.client.get(f"/api/tasks/{task_id}/download/落点.md")
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.data, content.encode("utf-8"))
        self.assertEqual(done["preview"]["content"], content)

    def test_selected_folder_is_used_for_confirm_download_and_followup(self):
        first = "# 会议纪要\n\n初稿\n"
        revised = "# 纪要\n\n改过了\n甲\n"
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "会议纪要.md", "content": first})]),
            completion(content="初稿写好了。"),
            completion(tool_calls=[tool_call("call_read", "read_file", {"path": "素材.txt"})]),
            completion(tool_calls=[tool_call("call_write2", "write_file", {"path": "纪要.md", "content": revised})]),
            completion(content="已改。"),
        ]
        task_id = self.start("先写一份会议纪要")
        self.poll(task_id, "awaiting_confirmation")
        self.confirm(task_id, approved=True, also_docx=False)
        self.poll(task_id, "delivered")
        self.assertEqual((self.workspace / "会议纪要.md").read_bytes(), first.encode("utf-8"))

        chosen = self.workspace / "新工作区"
        switched = self.client.post("/api/workspace", json={"path": str(chosen)})
        self.assertEqual(switched.status_code, 200, switched.get_data(as_text=True))
        self.assertEqual(Path(switched.get_json()["workspace"]), chosen.resolve())
        (chosen / "素材.txt").write_bytes((FACT + "\n").encode("utf-8"))
        (chosen / "纪要.md").write_bytes("旧纪要\n".encode("utf-8"))
        downloaded = self.client.get(f"/api/tasks/{task_id}/download/会议纪要.md")
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.data, first.encode("utf-8"))

        follow = self.client.post(
            f"/api/tasks/{task_id}/followup",
            json={"message": "读素材.txt，把纪要.md改掉", "api_key": API_KEY, "base_url": self.gateway.base_url},
        )
        self.assertEqual(follow.status_code, 200, follow.get_data(as_text=True))
        waiting = self.poll(task_id, "awaiting_confirmation")
        pending = waiting["pending_write"]
        self.assertEqual(pending["content"], revised)
        self.assertEqual(pending["preview"], revised)
        self.assertEqual(
            {item["path"]: item["action"] for item in pending["files"] if not item.get("optional")},
            {"纪要.md": "overwrite"},
        )
        self.assertEqual(Path(pending["workspace"]), chosen.resolve())
        self.assertEqual((chosen / "纪要.md").read_bytes(), "旧纪要\n".encode("utf-8"))
        self.assertEqual((self.workspace / "会议纪要.md").read_bytes(), first.encode("utf-8"))
        self.confirm(task_id, approved=True, also_docx=False)
        done = self.poll(task_id, "delivered")
        self.assertEqual(done["status_label"], "已交付")
        self.assertEqual((chosen / "纪要.md").read_bytes(), revised.encode("utf-8"))
        self.assertEqual((self.workspace / "会议纪要.md").read_bytes(), first.encode("utf-8"))
        self.assertFalse((self.workspace / "纪要.md").exists())
        new_download = self.client.get(f"/api/tasks/{task_id}/download/纪要.md")
        self.assertEqual(new_download.status_code, 200)
        self.assertEqual(new_download.data, revised.encode("utf-8"))
        old_download = self.client.get(f"/api/tasks/{task_id}/download/会议纪要.md")
        self.assertEqual(old_download.data, first.encode("utf-8"))
        self.assertIn(FACT, json.dumps(self.gateway.requests, ensure_ascii=False))

    def test_new_folder_creates_when_only_the_old_one_has_the_file(self):
        (self.workspace / "notes.txt").write_bytes("旧内容\n".encode("utf-8"))
        chosen = self.workspace / "新工作区"
        switched = self.client.post("/api/workspace", json={"path": str(chosen)})
        self.assertEqual(switched.status_code, 200, switched.get_data(as_text=True))
        content = "甲\n乙\n"
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "notes.txt", "content": content})]),
            completion(content="已写入。"),
        ]
        task_id = self.start("把 notes.txt 写到当前工作区")
        waiting = self.poll(task_id, "awaiting_confirmation")
        self.assertEqual(
            {item["path"]: item["action"] for item in waiting["pending_write"]["files"] if not item.get("optional")},
            {"notes.txt": "create"},
        )
        self.assertEqual(waiting["pending_write"]["content"], content)
        self.assertEqual(Path(waiting["pending_write"]["workspace"]), chosen.resolve())
        self.assertEqual((self.workspace / "notes.txt").read_bytes(), "旧内容\n".encode("utf-8"))
        self.assertFalse((chosen / "notes.txt").exists())
        self.confirm(task_id, approved=True, also_docx=False)
        done = self.poll(task_id, "delivered")
        self.assertEqual(done["status_label"], "已交付")
        self.assertEqual((chosen / "notes.txt").read_bytes(), content.encode("utf-8"))
        self.assertEqual((self.workspace / "notes.txt").read_bytes(), "旧内容\n".encode("utf-8"))
        saved = self.client.get(f"/api/tasks/{task_id}/download/notes.txt")
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.data, content.encode("utf-8"))


class FallbackTests(AgentCase):
    def test_json_tool_request_when_tool_calls_missing(self):
        (self.workspace / "notes.txt").write_text(FACT, encoding="utf-8")
        report = "# 纪要\n\n" + FACT + "\n"
        self.gateway.script = [
            completion(content=json.dumps({"tool": "read_file", "arguments": {"path": "notes.txt"}}, ensure_ascii=False)),
            completion(content="```json\n" + json.dumps(
                {"tool": "write_file", "arguments": {"path": "纪要.md", "content": report}},
                ensure_ascii=False,
            ) + "\n```"),
            completion(content=json.dumps({"final": "纪要已经写好"}, ensure_ascii=False)),
        ]
        task_id = self.start("读 notes.txt，写成纪要.md")
        self.poll(task_id, "awaiting_confirmation")
        self.confirm(task_id, approved=True)
        done = self.poll(task_id, "delivered")
        self.assertEqual(done["status_label"], "已交付")
        self.assertEqual((self.workspace / "纪要.md").read_bytes(), report.encode("utf-8"))
        self.assertTrue(any(item.get("content") == "纪要已经写好" for item in done["events"]))
        blob = json.dumps(self.gateway.requests, ensure_ascii=False)
        self.assertIn("工具 read_file 的结果", blob)
        self.assertIn(FACT, blob)
        roles = [item.get("role") for body in self.gateway.requests for item in body.get("messages", [])]
        self.assertNotIn("tool", roles)

    def test_rejects_tools_field_then_uses_json(self):
        self.gateway.script = [
            (400, {"error": {"message": "tools is not supported by this model", "type": "invalid_request_error"}}),
            completion(content=json.dumps({"tool": "set_plan", "arguments": {"steps": ["只列步骤", "直接说明"]}}, ensure_ascii=False)),
            completion(content=json.dumps({"final": "没有文件要写。"}, ensure_ascii=False)),
        ]
        task_id = self.start("先给个计划就行")
        done = self.poll(task_id, "answered")
        self.assertEqual(done["status_label"], "已回答")
        self.assertNotEqual(done["status_label"], "已交付")
        self.assertEqual(done["deliverables"], [])
        self.assertEqual(done["plan"], ["只列步骤", "直接说明"])
        self.assertTrue(any("JSON" in (item.get("summary") or "") for item in done["events"]))
        self.assertIn("tools", self.gateway.requests[0])
        self.assertNotIn("tools", self.gateway.requests[1])
        self.assertTrue(any(item.get("content") == "没有文件要写。" for item in done["events"]))


class GatewayErrorTests(AgentCase):
    def test_rejected_key(self):
        self.gateway.script = [
            (401, {"error": {"message": "Invalid token", "type": "invalid_request_error", "code": "invalid_api_key"}}),
        ]
        task_id = self.start("你好")
        done = self.poll(task_id, "error")
        self.assertEqual(done["error"]["code"], "rejected")
        self.assertIn("密钥被拒绝", done["error"]["message"])
        self.assertNotIn(API_KEY, json.dumps(done, ensure_ascii=False))

    def test_unreachable_gateway(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
        probe.close()
        self.flask.config["MODEL_TIMEOUT"] = 2
        response = self.client.post(
            "/api/tasks",
            json={
                "task": "写个说明",
                "model": "glm-4",
                "base_url": f"http://127.0.0.1:{closed}/v1",
                "api_key": API_KEY,
            },
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        task_id = response.get_json()["task"]["id"]
        done = self.poll(task_id, "error")
        self.assertEqual(done["error"]["code"], "unreachable")
        self.assertIn("连不上", done["error"]["message"])

    def test_missing_key_and_unknown_model(self):
        with mock.patch.dict("os.environ", {"NEWAPI_API_KEY": ""}, clear=False):
            missing = self.client.post("/api/tasks", json={"task": "写纪要", "api_key": ""})
        self.assertEqual(missing.status_code, 400)
        self.assertIn("密钥", missing.get_json()["error"])
        self.assertEqual(self.flask.config["TASKS"], {})
        bad_model = self.client.post(
            "/api/tasks",
            json={"task": "写纪要", "model": "gpt-4", "api_key": API_KEY, "base_url": self.gateway.base_url},
        )
        self.assertEqual(bad_model.status_code, 400)
        self.assertIn("deepseek-flash", bad_model.get_json()["error"])


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self.workspace.mkdir(exist_ok=True)

    def tearDown(self):
        cleanup_tmpdir(self.tmp)

    def test_read_write_and_escape(self):
        secret = self.workspace.parent / "secret-not-in-workspace.txt"
        secret.write_text("no", encoding="utf-8")
        self.addCleanup(lambda: secret.unlink(missing_ok=True))
        with self.assertRaises(tools.ToolError):
            tools.read_file(self.workspace, "../secret-not-in-workspace.txt")
        with self.assertRaises(tools.ToolError):
            tools.write_file(self.workspace, "../secret-not-in-workspace.txt", "x")
        self.assertEqual(secret.read_text(encoding="utf-8"), "no")
        (self.workspace / ".env").write_text("NEWAPI_API_KEY=sk-test-key\n", encoding="utf-8")
        with self.assertRaises(tools.ToolError):
            tools.read_file(self.workspace, ".env")
        tools.write_file(self.workspace, "子目录/说明.md", "# 说明\n")
        listing = tools.list_files(self.workspace)
        self.assertIn("子目录/说明.md", listing)
        self.assertNotIn(".env", listing)
        text = tools.read_file(self.workspace, "子目录/说明.md")
        self.assertIn("# 说明", text)
        self.assertNotIn("\\", tools.list_files(self.workspace))

    def test_backslash_utf8_and_exact_bytes(self):
        tools.write_file(self.workspace, "子目录\\说明.md", "甲\n乙\n")
        listing = tools.list_files(self.workspace)
        self.assertIn("子目录/说明.md", listing)
        self.assertNotIn("\\", listing)
        saved = self.workspace / "子目录" / "说明.md"
        self.assertEqual(saved.read_bytes(), "甲\n乙\n".encode("utf-8"))
        text = tools.read_file(self.workspace, "子目录\\说明.md")
        self.assertIn("甲", text)
        crlf = "第一行\r\n第二行\n"
        tools.write_file(self.workspace, "原文.md", crlf)
        self.assertEqual((self.workspace / "原文.md").read_bytes(), crlf.encode("utf-8"))

    def test_private_and_unlisted_urls(self):
        def explode(*_args, **_kwargs):
            raise AssertionError("不应该解析域名")

        with mock.patch("tools.socket.getaddrinfo", explode):
            with self.assertRaises(tools.ToolError) as caught:
                tools.fetch_url("http://evil.example/a", "请看 http://example.com/a", "")
        self.assertIn("不在本次任务", str(caught.exception))
        with self.assertRaises(tools.ToolError) as private:
            tools.fetch_url("http://127.0.0.1/secret", "打开 http://127.0.0.1/secret", "")
        self.assertIn("内网", str(private.exception))
        with self.assertRaises(tools.ToolError):
            tools.fetch_url("http://169.254.169.254/latest", "打开 http://169.254.169.254/latest", "")
        with self.assertRaises(tools.ToolError):
            tools.fetch_url("file:///etc/passwd", "看 file:///etc/passwd", "")
        self.assertFalse(tools.host_is_public("10.1.2.3"))
        self.assertFalse(tools.host_is_public("192.168.0.8"))
        self.assertFalse(tools.host_is_public("100.64.0.1"))
        self.assertFalse(tools.host_is_public("localhost"))
        self.assertTrue(tools._ip_ok(__import__("ipaddress").ip_address("1.1.1.1")))

    def test_fetch_allowlist_and_redirect(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/jump"):
                    self.send_response(302)
                    self.send_header("Location", "http://10.1.2.3/secret")
                    self.end_headers()
                    return
                body = "<html><body><h1>值班说明</h1><script>bad()</script><p>周四前提交</p></body></html>".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        real_ips = tools._public_ips

        def fake_ips(host):
            if host == "127.0.0.1":
                return ["127.0.0.1"]
            return real_ips(host)

        try:
            page = f"http://127.0.0.1:{port}/note"
            with mock.patch("tools._public_ips", fake_ips):
                text = tools.fetch_url(page, "不用这个链接", allowlist="127.0.0.1")
                self.assertIn("值班说明", text)
                self.assertIn("周四前提交", text)
                self.assertNotIn("bad()", text)
                with self.assertRaises(tools.ToolError) as jumped:
                    tools.fetch_url(f"http://127.0.0.1:{port}/jump", f"打开 http://127.0.0.1:{port}/jump", "")
                self.assertIn("另一个站点", str(jumped.exception))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


class ParserTests(unittest.TestCase):
    def test_nested_and_fenced_json(self):
        text = '好。\n```json\n{"tool":"write_file","arguments":{"path":"a.md","content":"# 标题\\n正文"}}\n```'
        parsed = parse_tool_payload(text)
        self.assertEqual(parsed["tool"], "write_file")
        self.assertEqual(parsed["arguments"]["path"], "a.md")
        final = parse_tool_payload('{"final":"写完了"}')
        self.assertEqual(final["final"], "写完了")
        prose = "这是说明。" + ("甲" * 120) + '\n顺便提到 {"name":"不是工具"}'
        self.assertIsNone(parse_tool_payload(prose))


class ProjectFileTests(unittest.TestCase):
    def test_page_lists_models_and_confirm(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(lambda: cleanup_tmpdir(folder))
        flask = app_module.create_app(folder.name)
        client = flask.test_client()
        page = client.get("/")
        script = client.get("/static/app.js")
        self.addCleanup(page.close)
        self.addCleanup(script.close)
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        for phrase in ("办公助手", "deepseek-flash", "glm-4", "规划", "执行", "交付", "确认写入", "继续问这件事", "取消任务", "保存路径", "选择文件夹", "恢复默认", "任务记录", "添加工作区", "添加模型", "使用中"):
            self.assertIn(phrase, html)
        self.assertNotIn("东方国信 · 实习演示", html)
        self.assertNotIn("brand-sub", html)
        self.assertEqual(script.status_code, 200)
        script_text = script.get_data(as_text=True)
        self.assertIn("awaiting_confirmation", script_text)
        for phrase in ("已交付", "已回答", "未生成文件", "上次没跑完", "/cancel", "/api/workspace"):
            self.assertIn(phrase, script_text)
        self.assertNotIn("东方国信 · 实习演示", script_text)
        css = (ROOT / "static" / "app.css").read_text(encoding="utf-8")
        self.assertNotIn("brand-sub", css)
        self.assertNotIn("东方国信 · 实习演示", css)

    def test_readme_bat_and_no_secrets(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for phrase in (
            "New API",
            "deepseek-flash",
            "glm-4",
            "python app.py",
            "wslc start new-api",
            ".venv",
            "示例-会议记录.txt",
            "确认写入",
            "已交付",
            "已回答",
            "未生成文件",
            "取消任务",
            "把约定单独写成一节",
        ):
            self.assertIn(phrase, readme)
        self.assertNotRegex(readme, r"sk-[A-Za-z0-9]{20,}")
        raw = (ROOT / "启动办公助手.bat").read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIsNone(re.search(br"(?<!\r)\n", raw))
        text = raw.decode("utf-8-sig")
        self.assertIn("wslc start new-api", text)
        self.assertIn("app.py", text)
        self.assertIn("4721", text)
        self.assertNotIn("Docker Desktop", text)
        self.assertFalse((ROOT / "Dockerfile").exists())
        self.assertFalse((ROOT / "docker-compose.yml").exists())
        pattern = re.compile(r"sk-[A-Za-z0-9]{20,}")
        for path in ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or ".venv" in path.parts:
                continue
            # 本机 .env 本来就是放密钥的地方，而且不会进仓库。
            if path.name == ".env":
                continue
            if path.suffix.lower() in {".png", ".docx", ".zip"}:
                continue
            blob = path.read_text(encoding="utf-8", errors="ignore")
            self.assertIsNone(pattern.search(blob), str(path))

    def test_windows_packaging_files(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        command = "python -m PyInstaller --noconfirm --clean 办公助手.spec"
        self.assertIn(command, readme)
        self.assertIn("打包成exe.bat", readme)
        self.assertIn("保存路径", readme)
        self.assertIn("选择文件夹", readme)
        bat = (ROOT / "打包成exe.bat").read_bytes()
        self.assertTrue(bat.startswith(b"\xef\xbb\xbf"))
        self.assertIsNone(re.search(br"(?<!\r)\n", bat))
        bat_text = bat.decode("utf-8-sig")
        self.assertIn(command, bat_text)
        self.assertNotIn("Docker", bat_text)
        spec = (ROOT / "办公助手.spec").read_text(encoding="utf-8")
        self.assertIn("templates", spec)
        self.assertIn("static", spec)
        self.assertIn("示例-会议记录.txt", spec)
        self.assertIn("console=True", spec)
        self.assertIn('name="运行客户端"', spec)
        self.assertIn("运行客户端.exe", readme)
        self.assertIn("运行客户端.exe", bat_text)
        self.assertIn("https://github.com/specterahh/Project2/releases/tag/v2026.12.08", readme)
        update_log = (ROOT / "更新记录.md").read_text(encoding="utf-8")
        self.assertIn("v2026.12.08", update_log)
        self.assertIn("运行客户端.exe", update_log)
        self.assertNotIn("Docker", spec)
        for module in ("tool_registry", "office_files", "task_store"):
            self.assertIn(module, spec)
        launcher_text = (ROOT / "launcher.py").read_text(encoding="utf-8")
        self.assertNotIn("Docker", launcher_text)
        self.assertIn("wslc start new-api", launcher_text)
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        for name in ("dist/", "build/", "workspace_setting.json", "*.exe", "office_tasks.sqlite"):
            self.assertIn(name, gitignore)


class WorkspacePathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        cleanup_tmpdir(self.tmp)

    def test_relative_backslash_quotes_and_windows_drive(self):
        got = workspace_config.parse_workspace_path("子目录\\材料", self.base)
        self.assertEqual(got, (self.base / "子目录" / "材料").resolve())
        quoted = workspace_config.parse_workspace_path('"' + str(self.base / "材料") + '"', self.base)
        self.assertEqual(quoted, (self.base / "材料").resolve())
        with self.assertRaises(workspace_config.WorkspaceError) as empty:
            workspace_config.parse_workspace_path("   ", self.base)
        self.assertIn("填写", str(empty.exception))
        if os.name == "nt":
            missing = Path("C:/no-such-parent-workbuddy/材料")
            with self.assertRaises(workspace_config.WorkspaceError):
                workspace_config.prepare_workspace(missing, self.base / "app")
        else:
            with self.assertRaises(workspace_config.WorkspaceError) as drive:
                workspace_config.parse_workspace_path("C:\\Users\\实习生\\材料", self.base)
            self.assertIn("Windows", str(drive.exception))

    def test_prepare_creates_leaf_and_rejects_unusable_paths(self):
        install = self.base / "app"
        install.mkdir()
        parent = self.base / "docs"
        parent.mkdir()
        target = parent / "材料"
        got = workspace_config.prepare_workspace(target, install)
        self.assertEqual(got, target.resolve())
        self.assertTrue(target.is_dir())
        file_path = parent / "a.txt"
        file_path.write_text("x", encoding="utf-8")
        with self.assertRaises(workspace_config.WorkspaceError) as not_dir:
            workspace_config.prepare_workspace(file_path, install)
        self.assertIn("文件", str(not_dir.exception))
        missing = self.base / "missing" / "child"
        with self.assertRaises(workspace_config.WorkspaceError) as no_parent:
            workspace_config.prepare_workspace(missing, install)
        self.assertIn("上一级", str(no_parent.exception))
        self.assertFalse((self.base / "missing").exists())
        with self.assertRaises(workspace_config.WorkspaceError) as wraps:
            workspace_config.prepare_workspace(self.base, install)
        self.assertIn("程序", str(wraps.exception))
        nested = install / "workspace"
        self.assertEqual(workspace_config.prepare_workspace(nested, install), nested.resolve())

    def test_setting_roundtrip_keeps_unicode(self):
        folder = self.base / "会议材料"
        folder.mkdir()
        path = self.base / "workspace_setting.json"
        workspace_config.write_setting(path, folder)
        raw = path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn("会议材料".encode("utf-8"), raw)
        saved, error = workspace_config.read_setting(path)
        self.assertIsNone(error)
        self.assertEqual(Path(saved), folder.resolve() if os.name != "nt" else Path(str(folder)))
        self.assertEqual(Path(saved), Path(str(folder)))
        path.write_text("{", encoding="utf-8")
        saved, error = workspace_config.read_setting(path)
        self.assertIsNone(saved)
        self.assertIn("读不了", error)


class WorkspaceApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "current"
        self.workspace.mkdir()
        self.settings = self.root / "workspace_setting.json"
        self.flask = app_module.create_app(self.workspace, settings_path=self.settings)
        self.client = TrackingClient(self.flask.test_client())

    def tearDown(self):
        self.client.close()
        cleanup_tmpdir(self.tmp)

    def test_change_persists_resets_and_rejects_bad_paths(self):
        current = self.client.get("/api/workspace").get_json()
        self.assertEqual(Path(current["workspace"]), self.workspace.resolve())
        self.assertTrue(current["workspace_is_default"])
        before = current["workspace"]

        empty = self.client.post("/api/workspace", json={"path": "  "})
        self.assertEqual(empty.status_code, 400)
        self.assertIn("填写", empty.get_json()["error"])

        not_dir = self.root / "not-a-dir.txt"
        not_dir.write_text("x", encoding="utf-8")
        rejected = self.client.post("/api/workspace", json={"path": str(not_dir)})
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("文件", rejected.get_json()["error"])

        missing = self.root / "nope" / "child"
        missing_response = self.client.post("/api/workspace", json={"path": str(missing)})
        self.assertEqual(missing_response.status_code, 400)
        self.assertIn("上一级", missing_response.get_json()["error"])
        self.assertFalse((self.root / "nope").exists())

        wrapped = self.client.post("/api/workspace", json={"path": str(ROOT)})
        self.assertEqual(wrapped.status_code, 400, wrapped.get_data(as_text=True))
        self.assertIn("程序", wrapped.get_json()["error"])
        parent = self.client.post("/api/workspace", json={"path": str(ROOT.parent)})
        self.assertEqual(parent.status_code, 400)
        self.assertIn("程序", parent.get_json()["error"])

        if os.name != "nt":
            windows = self.client.post("/api/workspace", json={"path": r"C:\Users\实习生\材料"})
            self.assertEqual(windows.status_code, 400)
            self.assertIn("Windows", windows.get_json()["error"])

        self.assertEqual(self.client.get("/api/workspace").get_json()["workspace"], before)
        self.assertFalse(self.settings.exists())

        chosen = self.root / "会议材料"
        saved = self.client.post("/api/workspace", json={"path": '"' + str(chosen) + '"'})
        self.assertEqual(saved.status_code, 200, saved.get_data(as_text=True))
        body = saved.get_json()
        self.assertEqual(Path(body["workspace"]), chosen.resolve())
        self.assertFalse(body["workspace_is_default"])
        self.assertTrue(chosen.is_dir())
        stored = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(Path(stored["path"]), chosen.resolve())

        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": str(self.workspace)}, clear=False):
            restarted = app_module.create_app(settings_path=self.settings)
        restarted_client = TrackingClient(restarted.test_client())
        self.addCleanup(restarted_client.close)
        again = restarted_client.get("/api/workspace").get_json()
        self.assertEqual(Path(again["workspace"]), chosen.resolve())
        self.assertEqual(Path(again["workspace_default"]), self.workspace.resolve())
        self.assertFalse(again["workspace_is_default"])
        self.assertEqual(again["workspace_warning"], "")

        reset = self.client.post("/api/workspace", json={"reset": True})
        self.assertEqual(reset.status_code, 200, reset.get_data(as_text=True))
        self.assertEqual(Path(reset.get_json()["workspace"]), self.workspace.resolve())
        self.assertTrue(reset.get_json()["workspace_is_default"])
        self.assertFalse(self.settings.exists())

    def test_unusable_saved_path_falls_back_to_default(self):
        parent = self.root / "parent"
        parent.mkdir()
        nested = parent / "child"
        created = self.client.post("/api/workspace", json={"path": str(nested)})
        self.assertEqual(created.status_code, 200, created.get_data(as_text=True))
        shutil.rmtree(parent)
        self.settings.write_text("{", encoding="utf-8")
        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": str(self.workspace)}, clear=False):
            restarted = app_module.create_app(settings_path=self.settings)
        client = TrackingClient(restarted.test_client())
        self.addCleanup(client.close)
        body = client.get("/api/workspace").get_json()
        self.assertEqual(Path(body["workspace"]), self.workspace.resolve())
        self.assertIn("读不了", body["workspace_warning"])
        self.assertFalse(parent.exists())

        bad = self.root / "file.txt"
        bad.write_text("x", encoding="utf-8")
        workspace_config.write_setting(self.settings, bad)
        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": str(self.workspace)}, clear=False):
            again = app_module.create_app(settings_path=self.settings)
        again_client = TrackingClient(again.test_client())
        self.addCleanup(again_client.close)
        fallen = again_client.get("/api/config").get_json()
        self.assertEqual(Path(fallen["workspace"]), self.workspace.resolve())
        self.assertIn("文件", fallen["workspace_warning"])

    def test_browse_fills_a_path_without_switching(self):
        picked = str(self.root / "picked")
        with mock.patch("launcher.pick_folder", return_value=picked):
            response = self.client.post("/api/workspace/browse", json={})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["path"], picked)
        self.assertFalse(response.get_json()["cancelled"])
        self.assertEqual(Path(self.client.get("/api/workspace").get_json()["workspace"]), self.workspace.resolve())
        with mock.patch("launcher.pick_folder", return_value=None):
            cancelled = self.client.post("/api/workspace/browse", json={})
        self.assertTrue(cancelled.get_json()["cancelled"])
        with mock.patch("launcher.pick_folder", side_effect=launcher.FolderDialogError("弹不出")):
            failed = self.client.post("/api/workspace/browse", json={})
        self.assertEqual(failed.status_code, 400)
        self.assertIn("弹不出", failed.get_json()["error"])


class LauncherTests(unittest.TestCase):
    def test_port_open_and_closed(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        self.assertTrue(launcher.port_open(port, timeout=0.5))
        sock.close()
        self.assertFalse(launcher.port_open(port, timeout=0.2))

    def test_new_api_is_left_alone_when_the_port_is_open(self):
        calls = []
        logs = []
        ok = launcher.ensure_new_api(
            port_open_fn=lambda port: True,
            run_fn=lambda argv: calls.append(argv) or True,
            which_fn=lambda name: "wslc",
            sleep_fn=lambda _seconds: None,
            log=logs.append,
        )
        self.assertTrue(ok)
        self.assertEqual(calls, [])
        self.assertTrue(any("不再启动第二个" in line for line in logs))

    def test_new_api_starts_with_the_same_fallback_as_the_bat(self):
        calls = []

        def run_fn(argv):
            calls.append(list(argv))
            return argv[1] != "start"

        state = {"checks": 0}

        def port_open_fn(_port):
            state["checks"] += 1
            return state["checks"] > 3

        logs = []
        ok = launcher.ensure_new_api(
            port_open_fn=port_open_fn,
            run_fn=run_fn,
            which_fn=lambda name: "wslc",
            sleep_fn=lambda _seconds: None,
            log=logs.append,
        )
        self.assertTrue(ok)
        self.assertEqual(calls[0], ["wslc", "start", "new-api"])
        self.assertEqual(calls[1], list(launcher.NEWAPI_RUN))
        self.assertNotIn("Docker", " ".join(" ".join(item) for item in calls))
        self.assertTrue(any("wslc run -d --name new-api" in line for line in logs))

    def test_missing_wslc_does_not_start_the_app(self):
        logs = []

        def run_fn(_argv):
            raise AssertionError("没有 wslc 时不应该执行命令")

        ok = launcher.ensure_new_api(
            port_open_fn=lambda _port: False,
            run_fn=run_fn,
            which_fn=lambda _name: None,
            sleep_fn=lambda _seconds: None,
            log=logs.append,
        )
        self.assertFalse(ok)
        self.assertIn("找不到 wslc", "\n".join(logs))

    def test_gives_up_when_port_never_opens(self):
        logs = []
        ok = launcher.ensure_new_api(
            port_open_fn=lambda _port: False,
            run_fn=lambda _argv: False,
            which_fn=lambda _name: "wslc",
            sleep_fn=lambda _seconds: None,
            log=logs.append,
        )
        self.assertFalse(ok)
        text = "\n".join(logs)
        self.assertIn("没有响应", text)
        self.assertIn("浏览器也不会打开", text)
        self.assertNotIn("Docker", text)

    def test_pick_folder_explains_when_there_is_no_window(self):
        with self.assertRaises(launcher.FolderDialogError) as caught:
            launcher.pick_folder(system="posix")
        self.assertIn("保存路径", str(caught.exception))

    def test_pick_folder_on_windows_uses_powershell_and_can_cancel(self):
        seen = {}

        def runner(argv, env):
            seen["argv"] = argv
            seen["env"] = env
            return "D:\\实习\\材料"

        chosen = launcher.pick_folder("D:\\old", runner=runner, system="nt")
        self.assertEqual(chosen, "D:\\实习\\材料")
        self.assertEqual(seen["argv"][:4], ["powershell", "-NoProfile", "-STA", "-Command"])
        self.assertIn("FolderBrowserDialog", seen["argv"][4])
        self.assertNotIn("docker", seen["argv"][4].lower())
        self.assertEqual(seen["env"]["WORKBUDDY_BROWSE_INITIAL"], "D:\\old")
        self.assertIsNone(launcher.pick_folder("D:\\old", runner=lambda _argv, _env: "  ", system="nt"))
        raw = "D:\\实习\\材料".encode("utf-16")
        self.assertIn("实习", launcher._decode_output(raw))
        self.assertIn("材料", launcher._decode_output("D:\\实习\\材料".encode("utf-8")))


class OfficeToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)

    def tearDown(self):
        cleanup_tmpdir(self.tmp)

    def test_docx_round_trip_text(self):
        import office_files

        target = self.workspace / "说明.docx"
        tools.write_file(self.workspace, "说明.docx", "# 会议纪要\n\n周四中午前交出清单。\n")
        text = tools.read_file(self.workspace, "说明.docx")
        self.assertIn("会议纪要", text)
        self.assertIn("周四中午前", text)
        self.assertIn("Word", text)
        described = office_files.describe_file(target)
        self.assertIn("会议纪要", described["content"])
        self.assertTrue(any(block.get("kind") == "heading" for block in described["blocks"]))

    def test_xlsx_cells_and_formula_text(self):
        import office_files

        artifact = office_files.build(
            ".xlsx",
            "",
            [{"name": "清单", "rows": [["事项", "时间"], ["交出清单", "周四中午前"], ["公式", "=1+1"]]}],
        )
        (self.workspace / "清单.xlsx").write_bytes(artifact.data)
        text = tools.read_file(self.workspace, "清单.xlsx")
        self.assertIn("周四中午前", text)
        self.assertIn("清单", text)
        self.assertIn("=1+1", artifact.preview)
        from openpyxl import load_workbook

        workbook = load_workbook(self.workspace / "清单.xlsx")
        self.assertEqual(workbook.active["B2"].value, "周四中午前")
        self.assertEqual(workbook.active["B3"].data_type, "s")
        self.assertEqual(workbook.active["B3"].value, "=1+1")
        workbook.close()

    def test_pdf_chinese_and_special_characters(self):
        import office_files

        artifact = office_files.build(".pdf", "# 会议纪要\n\n周四中午前交出清单。a < b & c。\n", None)
        self.assertTrue(artifact.data.startswith(b"%PDF"))
        self.assertIn("周四中午前", artifact.preview)
        self.assertNotIn("不会再生成", artifact.note)
        self.assertNotIn("复杂版式", artifact.note)
        (self.workspace / "纪要.pdf").write_bytes(artifact.data)
        text = tools.read_file(self.workspace, "纪要.pdf")
        self.assertIn("周四中午前", text)
        self.assertIn("PDF", text)

    def test_unreadable_pdf_explains(self):
        (self.workspace / "坏.pdf").write_bytes(b"not a pdf")
        with self.assertRaises(tools.ToolError) as caught:
            tools.read_file(self.workspace, "坏.pdf")
        self.assertTrue(str(caught.exception))


class OfficeConfirmTests(AgentCase):
    def _offer_once(self, suffix, arguments, filename):
        import office_files

        calls = []
        real = office_files.build

        def wrapped(kind, content, sheets=None):
            artifact = real(kind, content, sheets)
            calls.append(artifact.data)
            return artifact

        final = "文件已写好。"
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", arguments)]),
            completion(content=final),
        ]
        with mock.patch("office_files.build", wrapped):
            task_id = self.start("写一份办公文件")
            waiting = self.poll(task_id, "awaiting_confirmation")
            self.assertEqual(len(calls), 1)
            self.assertNotIn("不会再生成", waiting["pending_write"].get("note") or "")
            self.assertFalse((self.workspace / filename).exists())
            self.confirm(task_id, approved=True, also_docx=False)
            done = self.poll(task_id, "delivered")
        self.assertEqual(len(calls), 1)
        self.assertEqual(done["status_label"], "已交付")
        self.assertEqual((self.workspace / filename).read_bytes(), calls[0])
        return waiting, done

    def test_xlsx_confirm_writes_the_offered_bytes(self):
        waiting, done = self._offer_once(
            ".xlsx",
            {
                "path": "清单.xlsx",
                "content": "",
                "sheets": [{"name": "清单", "rows": [["事项", "时间"], ["交出清单", "周四中午前"]]}],
            },
            "清单.xlsx",
        )
        self.assertEqual(waiting["pending_write"]["files"][0]["action"], "create")
        self.assertEqual(waiting["pending_write"]["format_label"], "Excel")
        self.assertIn("周四中午前", waiting["pending_write"]["preview"])
        self.assertTrue(any(block.get("kind") == "table" for block in waiting["pending_write"]["blocks"]))
        self.assertIn("清单.xlsx", [item["name"] for item in done["deliverables"]])
        saved = self.client.get(f"/api/tasks/{done['id']}/download/清单.xlsx")
        self.assertEqual(saved.status_code, 200)
        self.assertTrue(saved.data.startswith(b"PK"))

    def test_docx_and_pdf_confirm_write_offered_bytes(self):
        waiting, _done = self._offer_once(
            ".docx",
            {"path": "说明.docx", "content": "# 会议纪要\n\n周四中午前交出清单。\n"},
            "说明.docx",
        )
        self.assertIn("周四中午前", waiting["pending_write"]["preview"])
        self.assertEqual(waiting["pending_write"]["format_label"], "Word")
        waiting_pdf, _pdf = self._offer_once(
            ".pdf",
            {"path": "纪要.pdf", "content": "周四中午前交出清单。\n"},
            "纪要.pdf",
        )
        self.assertEqual(waiting_pdf["pending_write"]["format_label"], "PDF")
        self.assertIn("周四中午前", waiting_pdf["pending_write"]["preview"])
        self.assertTrue((self.workspace / "纪要.pdf").read_bytes().startswith(b"%PDF"))

    def test_reject_office_write_does_not_create_the_file(self):
        self.gateway.script = [
            completion(tool_calls=[tool_call(
                "call_write",
                "write_file",
                {"path": "清单.xlsx", "sheets": [{"name": "表", "rows": [["甲", "乙"]]}]},
            )]),
            completion(content="没有写。"),
        ]
        task_id = self.start("做一张表")
        waiting = self.poll(task_id, "awaiting_confirmation")
        self.assertEqual(waiting["pending_write"]["files"][0]["action"], "create")
        self.confirm(task_id, approved=False)
        done = self.poll(task_id, "no_file")
        self.assertEqual(done["status_label"], "未生成文件")
        self.assertFalse((self.workspace / "清单.xlsx").exists())

    def test_xlsx_overwrite_is_marked(self):
        import office_files

        existing = office_files.build(".xlsx", "", [{"name": "旧", "rows": [["旧内容"]]}])
        (self.workspace / "清单.xlsx").write_bytes(existing.data)
        self.gateway.script = [
            completion(tool_calls=[tool_call(
                "call_write",
                "write_file",
                {"path": "清单.xlsx", "sheets": [{"name": "新", "rows": [["新内容"]]}]},
            )]),
            completion(content="已覆盖。"),
        ]
        task_id = self.start("改表格")
        waiting = self.poll(task_id, "awaiting_confirmation")
        self.assertEqual(waiting["pending_write"]["files"][0]["action"], "overwrite")
        self.confirm(task_id, approved=True)
        self.poll(task_id, "delivered")
        text = tools.read_file(self.workspace, "清单.xlsx")
        self.assertIn("新内容", text)
        self.assertNotIn("旧内容", text)


class HistoryTests(AgentCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name) / "ws"
        self.workspace.mkdir()
        self.store_file = Path(self.tmp.name) / "office_tasks.sqlite"
        self.models_file = Path(self.tmp.name) / "models.json"
        self.settings_file = Path(self.tmp.name) / "workspace_setting.json"
        self.gateway = ScriptedGateway([])
        self.flask = app_module.create_app(
            self.workspace,
            settings_path=self.settings_file,
            store_path=self.store_file,
            models_path=self.models_file,
        )
        self.flask.config["CONFIRM_TIMEOUT"] = 5
        self.flask.config["MODEL_TIMEOUT"] = 5
        self.client = TrackingClient(self.flask.test_client())
        logging.getLogger("workbuddy").setLevel(logging.CRITICAL)

    def test_history_survives_restart_and_hides_the_key(self):
        self.gateway.script = [completion(content="只回答，不写文件。")]
        task_id = self.start("读一下会议记录")
        self.poll(task_id, "answered")
        blob = self.store_file.read_bytes()
        self.assertNotIn(API_KEY.encode(), blob)
        self.assertNotIn(b"sk-test-key", blob)
        for task in self.flask.config["TASKS"].values():
            if task.thread is not None:
                task.thread.join(timeout=3)
        self.client.close()
        restarted = app_module.create_app(
            self.workspace,
            settings_path=self.settings_file,
            store_path=self.store_file,
            models_path=self.models_file,
        )
        client = TrackingClient(restarted.test_client())
        self.addCleanup(client.close)
        self.addCleanup(lambda: _join_tasks(restarted))
        listed = client.get("/api/tasks").get_json()
        self.assertEqual(listed["history_error"], "")
        self.assertEqual(listed["tasks"][0]["id"], task_id)
        self.assertEqual(listed["tasks"][0]["status_label"], "已回答")
        self.gateway.script = [completion(content="接着说完了。")]
        follow = client.post(
            f"/api/tasks/{task_id}/followup",
            json={"message": "再补一句", "model": "deepseek-flash", "api_key": API_KEY, "base_url": self.gateway.base_url},
        )
        self.assertEqual(follow.status_code, 200, follow.get_data(as_text=True))
        deadline = time.time() + 6
        last = None
        while time.time() < deadline:
            last = client.get(f"/api/tasks/{task_id}").get_json()["task"]
            if last["status"] == "answered" and not last.get("inflight"):
                break
            time.sleep(0.03)
        self.assertEqual(last["status_label"], "已回答")
        history = json.dumps(self.gateway.requests[-1]["messages"], ensure_ascii=False)
        self.assertIn("读一下会议记录", history)
        self.assertIn("再补一句", history)
        _join_tasks(restarted)
        self.assertNotIn(API_KEY, self.store_file.read_text(encoding="utf-8", errors="ignore"))

    def test_unfinished_task_is_marked_after_restart(self):
        self.gateway.script = [completion(content="先回答。")]
        task_id = self.start("先记一笔")
        self.poll(task_id, "answered")
        for task in self.flask.config["TASKS"].values():
            if task.thread is not None:
                task.thread.join(timeout=3)
        import sqlite3

        with sqlite3.connect(self.store_file) as conn:
            payload = json.loads(conn.execute("SELECT payload FROM tasks").fetchone()[0])
            payload["status"] = "running"
            conn.execute("UPDATE tasks SET payload = ?", (json.dumps(payload, ensure_ascii=False),))
        restarted = app_module.create_app(
            self.workspace,
            settings_path=self.settings_file,
            store_path=self.store_file,
            models_path=self.models_file,
        )
        client = TrackingClient(restarted.test_client())
        self.addCleanup(client.close)
        self.addCleanup(lambda: _join_tasks(restarted))
        task = client.get(f"/api/tasks/{task_id}").get_json()["task"]
        self.assertEqual(task["status"], "interrupted")
        self.assertEqual(task["status_label"], "上次没跑完")
        self.assertIn("没做完", json.dumps(task["events"], ensure_ascii=False))

    def test_corrupt_store_is_explained(self):
        self.store_file.write_bytes(b"this is not a database")
        restarted = app_module.create_app(
            self.workspace,
            settings_path=self.settings_file,
            store_path=self.store_file,
            models_path=self.models_file,
        )
        client = TrackingClient(restarted.test_client())
        self.addCleanup(client.close)
        listed = client.get("/api/tasks").get_json()
        self.assertIn("读不了", listed["history_error"])
        self.assertEqual(listed["tasks"], [])
        page = client.get("/api/config").get_json()
        self.assertIn("读不了", page["history_error"])


class MultiWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "current"
        self.workspace.mkdir()
        self.settings = self.root / "workspace_setting.json"
        self.flask = app_module.create_app(self.workspace, settings_path=self.settings)
        self.client = TrackingClient(self.flask.test_client())

    def tearDown(self):
        for task in self.flask.config["TASKS"].values():
            with task.lock:
                if task.status == "awaiting_confirmation" and task.confirm_result is None:
                    task.confirm_result = {"approved": False, "also_docx": False}
                    task.confirm_event.set()
            if task.thread is not None:
                task.thread.join(timeout=3)
        self.client.close()
        cleanup_tmpdir(self.tmp)

    def test_add_switch_remove_and_restart(self):
        first = self.root / "会议材料"
        added = self.client.post("/api/workspaces", json={"action": "add", "name": "会议材料", "path": str(first)})
        self.assertEqual(added.status_code, 200, added.get_data(as_text=True))
        body = added.get_json()
        self.assertEqual(body["active_workspace_name"], "会议材料")
        self.assertEqual(Path(body["workspace"]), first.resolve())
        self.assertTrue(any(item["active"] and item["name"] == "会议材料" for item in body["workspaces"]))
        second = self.root / "另一夹"
        again = self.client.post("/api/workspaces", json={"action": "add", "name": "另一夹", "path": str(second)})
        self.assertEqual(again.status_code, 200, again.get_data(as_text=True))
        meeting = next(item for item in again.get_json()["workspaces"] if item["name"] == "会议材料")
        switched = self.client.post("/api/workspaces", json={"action": "switch", "id": meeting["id"]})
        self.assertEqual(switched.status_code, 200, switched.get_data(as_text=True))
        self.assertEqual(switched.get_json()["active_workspace_name"], "会议材料")
        stored = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(Path(stored["path"]), first.resolve())
        self.assertIn("会议材料".encode("utf-8"), self.settings.read_bytes())
        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": str(self.workspace)}, clear=False):
            restarted = app_module.create_app(settings_path=self.settings)
        client = TrackingClient(restarted.test_client())
        self.addCleanup(client.close)
        loaded = client.get("/api/workspace").get_json()
        self.assertEqual(loaded["active_workspace_name"], "会议材料")
        names = {item["name"] for item in loaded["workspaces"]}
        self.assertIn("另一夹", names)
        other = next(item for item in loaded["workspaces"] if item["name"] == "另一夹")
        removed = client.post("/api/workspaces", json={"action": "remove", "id": other["id"]})
        self.assertEqual(removed.status_code, 200, removed.get_data(as_text=True))
        self.assertNotIn("另一夹", {item["name"] for item in removed.get_json()["workspaces"]})
        self.assertTrue(second.is_dir())
        empty = self.client.post("/api/workspaces", json={"action": "add", "name": "  ", "path": str(self.root / "空名")})
        self.assertEqual(empty.status_code, 400)
        self.assertIn("名字", empty.get_json()["error"])

    def test_switch_rejected_while_a_task_is_waiting(self):
        content = "# 保持\n\n甲\n"
        gateway = ScriptedGateway([
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "会议纪要.md", "content": content})]),
            completion(content="写好了。"),
        ])
        self.addCleanup(gateway.close)
        started = self.client.post(
            "/api/tasks",
            json={"task": "写纪要", "model": "deepseek-flash", "base_url": gateway.base_url, "api_key": API_KEY},
        )
        self.assertEqual(started.status_code, 200, started.get_data(as_text=True))
        task_id = started.get_json()["task"]["id"]
        deadline = time.time() + 6
        while time.time() < deadline:
            current = self.client.get(f"/api/tasks/{task_id}").get_json()["task"]
            if current["status"] == "awaiting_confirmation":
                break
            time.sleep(0.03)
        self.assertEqual(current["status"], "awaiting_confirmation")
        other = self.root / "不能改"
        blocked = self.client.post("/api/workspaces", json={"action": "add", "name": "临时", "path": str(other)})
        self.assertEqual(blocked.status_code, 409)
        self.assertIn("没有改", blocked.get_json()["error"])
        self.assertFalse(other.exists())
        self.client.post(f"/api/tasks/{task_id}/confirm", json={"approved": False, "also_docx": False})
        deadline = time.time() + 6
        while time.time() < deadline:
            current = self.client.get(f"/api/tasks/{task_id}").get_json()["task"]
            if current["status"] in TERMINAL and not current.get("inflight"):
                break
            time.sleep(0.03)


class ModelConfigTests(AgentCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self.models_file = self.workspace / "models.json"
        self.gateway = ScriptedGateway([])
        self.flask = app_module.create_app(self.workspace, models_path=self.models_file)
        self.flask.config["CONFIRM_TIMEOUT"] = 5
        self.flask.config["MODEL_TIMEOUT"] = 5
        self.client = TrackingClient(self.flask.test_client())
        logging.getLogger("workbuddy").setLevel(logging.CRITICAL)

    def test_add_switch_persist_without_secrets(self):
        config = self.client.get("/api/config").get_json()
        self.assertEqual(config["models"], ["deepseek-flash", "glm-4"])
        self.assertEqual(config["model"], "deepseek-flash")
        added = self.client.post("/api/models", json={"name": "deepseek-chat", "temperature": 0.4})
        self.assertEqual(added.status_code, 200, added.get_data(as_text=True))
        self.assertIn("deepseek-chat", added.get_json()["models"])
        self.assertNotIn(API_KEY, self.models_file.read_text(encoding="utf-8"))
        switched = self.client.post("/api/models/active", json={"name": "glm-4"})
        self.assertEqual(switched.status_code, 200, switched.get_data(as_text=True))
        self.assertEqual(switched.get_json()["model"], "glm-4")
        restarted = app_module.create_app(self.workspace, models_path=self.models_file)
        client = TrackingClient(restarted.test_client())
        self.addCleanup(client.close)
        again = client.get("/api/models").get_json()
        self.assertEqual(again["model"], "glm-4")
        self.assertIn("deepseek-chat", again["models"])
        removed = client.post("/api/models/remove", json={"name": "glm-4"})
        self.assertEqual(removed.status_code, 400)
        self.assertIn("正在用", removed.get_json()["error"])
        bad = client.post("/api/models", json={"name": "sk-secret-model"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("不是密钥", bad.get_json()["error"])

    def test_running_task_keeps_its_model_when_the_active_one_changes(self):
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "纪要.md", "content": "甲\n"})]),
            completion(content="写好了。"),
        ]
        task_id = self.start("写一句")
        waiting = self.poll(task_id, "awaiting_confirmation")
        self.assertEqual(waiting["model"], "deepseek-flash")
        switched = self.client.post("/api/models/active", json={"name": "glm-4"})
        self.assertEqual(switched.status_code, 200, switched.get_data(as_text=True))
        self.assertIn("原来的模型", switched.get_json()["note"])
        same = self.client.get(f"/api/tasks/{task_id}").get_json()["task"]
        self.assertEqual(same["model"], "deepseek-flash")
        self.assertEqual(same["status"], "awaiting_confirmation")
        self.confirm(task_id, approved=True)
        done = self.poll(task_id, "delivered")
        self.assertEqual(done["model"], "deepseek-flash")
        self.assertEqual(self.gateway.requests[0]["model"], "deepseek-flash")


class AutonomyTests(AgentCase):
    def test_registry_lists_builtin_tools(self):
        import agent_loop

        self.assertEqual(
            agent_loop.registry.names(),
            {"set_plan", "list_files", "read_file", "fetch_url", "search_knowledge", "write_file"},
        )
        specs = agent_loop.registry.openai_tools()
        self.assertEqual([item["function"]["name"] for item in specs], [
            "set_plan", "list_files", "read_file", "fetch_url", "search_knowledge", "write_file",
        ])

    def test_long_plan_keeps_eight_steps(self):
        import agent_loop

        task = agent_loop.Task(
            "把这件事拆开",
            "deepseek-flash",
            self.gateway.base_url,
            API_KEY,
            self.workspace,
            "",
        )
        result = agent_loop._set_plan(task, [f"第{index}步" for index in range(1, 11)])
        self.assertEqual(len(task.plan), 8)
        self.assertEqual(task.plan[0], "第1步")
        self.assertEqual(task.plan[-1], "第8步")
        self.assertIn("前 8 步", result)

    def test_plan_index_moves_while_the_task_runs(self):
        (self.workspace / "notes.txt").write_text("甲\n", encoding="utf-8")
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_plan", "set_plan", {"steps": ["读记录", "写说明"]})]),
            completion(tool_calls=[tool_call("call_read", "read_file", {"path": "notes.txt"})]),
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "说明.md", "content": "甲\n"})]),
            completion(content="写好了。"),
        ]
        task_id = self.start("读 notes.txt 再写说明")
        waiting = self.poll(task_id, "awaiting_confirmation")
        self.assertEqual(waiting["plan"], ["读记录", "写说明"])
        self.assertEqual(waiting["plan_index"], 1)
        self.assertTrue(any(item.get("verify") == "ok" and item.get("name") == "read_file" for item in waiting["events"]))
        self.confirm(task_id, approved=True)
        done = self.poll(task_id, "delivered")
        self.assertTrue(any(item.get("verify") == "ok" and item.get("name") == "write_file" for item in done["events"]))

    def test_read_retries_then_succeeds(self):
        (self.workspace / "notes.txt").write_text("甲\n", encoding="utf-8")
        calls = {"n": 0}
        real = tools.read_file

        def flaky(workspace, path):
            calls["n"] += 1
            if calls["n"] == 1:
                raise tools.ToolError("没有这个文件：notes.txt")
            return real(workspace, path)

        self.gateway.script = [
            completion(tool_calls=[tool_call("call_read", "read_file", {"path": "notes.txt"})]),
            completion(content="读到了。"),
        ]
        with mock.patch("tools.read_file", flaky):
            task_id = self.start("读 notes.txt")
            done = self.poll(task_id, "answered")
        self.assertEqual(calls["n"], 2)
        notes = [item.get("summary") or "" for item in done["events"] if item.get("kind") == "note"]
        self.assertIn("没成，再试一次。", notes)
        self.assertNotIn("试了几次，停了。", notes)
        self.assertTrue(any(item.get("verify") == "ok" for item in done["events"]))

    def test_read_gives_up_after_retries(self):
        def missing(_workspace, _path):
            raise tools.ToolError("没有这个文件：notes.txt")

        self.gateway.script = [
            completion(tool_calls=[tool_call("call_read", "read_file", {"path": "notes.txt"})]),
            completion(content="读不到。"),
        ]
        with mock.patch("tools.read_file", missing):
            task_id = self.start("读 notes.txt")
            done = self.poll(task_id, "answered")
        notes = [item.get("summary") or "" for item in done["events"] if item.get("kind") == "note"]
        self.assertEqual(notes.count("没成，再试一次。"), 2)
        self.assertIn("试了几次，停了。", notes)

    def test_confirmed_write_is_checked_and_rewritten_once(self):
        content = "甲\n"
        calls = {"n": 0}
        real = tools.write_file

        def skip_once(workspace, rel, body, also_docx=False):
            calls["n"] += 1
            if calls["n"] == 1:
                return [rel.replace("\\", "/")]
            return real(workspace, rel, body, also_docx)

        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "说明.md", "content": content})]),
            completion(content="写好了。"),
        ]
        with mock.patch("tools.write_file", skip_once):
            task_id = self.start("写说明")
            self.poll(task_id, "awaiting_confirmation")
            self.confirm(task_id, approved=True)
            done = self.poll(task_id, "delivered")
        self.assertEqual(calls["n"], 2)
        self.assertEqual((self.workspace / "说明.md").read_bytes(), content.encode("utf-8"))
        self.assertTrue(any((item.get("summary") or "") == "文件没对上，再写一次。" for item in done["events"]))
        self.assertTrue(any(item.get("verify") == "ok" and item.get("name") == "write_file" for item in done["events"]))


class ConversationStoreTests(HistoryTests):
    def test_events_and_turns_survive_in_sqlite(self):
        self.gateway.script = [completion(content="只回答，不写文件。")]
        task_id = self.start("记住这句对话")
        self.poll(task_id, "answered")
        for task in self.flask.config["TASKS"].values():
            if task.thread is not None:
                task.thread.join(timeout=3)
        import sqlite3

        with sqlite3.connect(self.store_file) as conn:
            kinds = [row[0] for row in conn.execute("SELECT kind FROM events WHERE task_id = ?", (task_id,))]
            turns = list(conn.execute("SELECT role, content FROM turns WHERE task_id = ? ORDER BY seq", (task_id,)))
        self.assertIn("user", kinds)
        self.assertIn("assistant", kinds)
        self.assertIn(("user", "记住这句对话"), turns)
        self.assertTrue(any(role == "assistant" and "只回答" in content for role, content in turns))
        blob = self.store_file.read_bytes()
        self.assertNotIn(API_KEY.encode(), blob)
        restarted = app_module.create_app(
            self.workspace,
            settings_path=self.settings_file,
            store_path=self.store_file,
            models_path=self.models_file,
        )
        client = TrackingClient(restarted.test_client())
        self.addCleanup(client.close)
        self.addCleanup(lambda: _join_tasks(restarted))
        task = client.get(f"/api/tasks/{task_id}").get_json()["task"]
        self.assertIn("记住这句对话", [item.get("content") for item in task["events"] if item.get("kind") == "user"])
        self.assertIn("只回答，不写文件。", [item.get("content") for item in task["events"] if item.get("kind") == "assistant"])


if __name__ == "__main__":
    unittest.main()
