"""对着本机假的 OpenAI 兼容接口，检查规划、工具、确认写入、报告、兜底和追问。"""

from __future__ import annotations

import json
import logging
import re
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
import tools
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


def cleanup_tmpdir(directory: tempfile.TemporaryDirectory) -> None:
    last = None
    for _ in range(10):
        try:
            directory.cleanup()
            return
        except OSError as exc:
            last = exc
            time.sleep(0.05)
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
        for phrase in ("办公助手", "deepseek-flash", "glm-4", "规划", "执行", "交付", "确认写入", "继续问这件事", "取消任务"):
            self.assertIn(phrase, html)
        self.assertEqual(script.status_code, 200)
        script_text = script.get_data(as_text=True)
        self.assertIn("awaiting_confirmation", script_text)
        for phrase in ("已交付", "已回答", "未生成文件", "/cancel"):
            self.assertIn(phrase, script_text)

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
            if path.suffix.lower() in {".png", ".docx", ".zip"}:
                continue
            blob = path.read_text(encoding="utf-8", errors="ignore")
            self.assertIsNone(pattern.search(blob), str(path))


if __name__ == "__main__":
    unittest.main()
