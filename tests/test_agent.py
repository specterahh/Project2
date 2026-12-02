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
        handler = self._handler()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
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
                raw = self.rfile.read(length) if length else self.rfile.read(65536)
                try:
                    body = json.loads(raw.decode() or "{}")
                except json.JSONDecodeError:
                    body = {"_raw": raw.decode("utf-8", "replace")}
                gateway.requests.append(body)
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
        self.client = self.flask.test_client()
        logging.getLogger("workbuddy").setLevel(logging.CRITICAL)

    def tearDown(self):
        deadline = time.time() + 2
        while time.time() < deadline:
            busy = False
            for task in list(self.flask.config["TASKS"].values()):
                with task.lock:
                    if task.status == "awaiting_confirmation" and task.confirm_result is None:
                        task.confirm_result = {"approved": False, "also_docx": False}
                        task.confirm_event.set()
                    if task.status in {"running", "awaiting_confirmation"}:
                        busy = True
            if not busy:
                break
            time.sleep(0.05)
        for task in self.flask.config["TASKS"].values():
            if task.thread is not None:
                task.thread.join(timeout=6)
        self.gateway.close()
        self.tmp.cleanup()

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
            if last["status"] == status:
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
        self.assertFalse((self.workspace / "会议纪要.md").exists())
        self.assertFalse(waiting["pending_write"]["overwrite"])
        self.assertIn("会议纪要.md", waiting["pending_write"]["path"])
        self.assertTrue(any(item.get("name") == "read_file" and item.get("status") == "done" for item in waiting["events"]))
        self.assertTrue(any(FACT in json.dumps(body, ensure_ascii=False) for body in self.gateway.requests))
        self.assertTrue(self.gateway.requests[0].get("tools"))

        self.confirm(task_id, approved=True, also_docx=False)
        done = self.poll(task_id, "done")
        self.assertEqual((self.workspace / "会议纪要.md").read_text(encoding="utf-8"), report)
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
        done = self.poll(task_id, "done")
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
        self.assertEqual(target.read_text(encoding="utf-8"), "旧内容")
        self.confirm(task_id, approved=True)
        self.poll(task_id, "done")
        self.assertEqual(target.read_text(encoding="utf-8"), "新内容")

    def test_docx_export_after_confirm(self):
        content = "# 会议纪要\n\n- 周四前交出清单\n"
        self.gateway.script = [
            completion(tool_calls=[tool_call("call_write", "write_file", {"path": "会议纪要.md", "content": content})]),
            completion(content="两份都好了。"),
        ]
        task_id = self.start("写纪要并导出")
        self.poll(task_id, "awaiting_confirmation")
        self.confirm(task_id, approved=True, also_docx=True)
        done = self.poll(task_id, "done")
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
        done = self.poll(task_id, "done")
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
            done = self.poll(task_id, "done")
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
        self.poll(task_id, "done")
        response = self.client.post(
            f"/api/tasks/{task_id}/followup",
            json={"message": "把标题改成修订版", "model": "glm-4", "api_key": API_KEY, "base_url": self.gateway.base_url},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["task"]["id"], task_id)
        self.poll(task_id, "awaiting_confirmation")
        self.confirm(task_id, approved=True)
        done = self.poll(task_id, "done")
        self.assertEqual(done["turns"], 2)
        self.assertEqual(done["model"], "glm-4")
        self.assertEqual((self.workspace / "报告.md").read_text(encoding="utf-8"), "# 修订版\n\n改过了\n")
        listed = self.client.get("/api/tasks").get_json()["tasks"]
        self.assertEqual([item["id"] for item in listed], [task_id])
        history = json.dumps(self.gateway.requests[-1]["messages"], ensure_ascii=False)
        self.assertIn("读取 notes.txt 写一份报告", history)
        self.assertIn("把标题改成修订版", history)
        self.assertIn(FACT, history)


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
        done = self.poll(task_id, "done")
        self.assertEqual((self.workspace / "纪要.md").read_text(encoding="utf-8"), report)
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
        done = self.poll(task_id, "done")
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
        self.tmp.cleanup()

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
        self.addCleanup(folder.cleanup)
        flask = app_module.create_app(folder.name)
        client = flask.test_client()
        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        for phrase in ("办公助手", "deepseek-flash", "glm-4", "规划", "执行", "交付", "确认写入", "继续问这件事"):
            self.assertIn(phrase, html)
        script = client.get("/static/app.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("awaiting_confirmation", script.get_data(as_text=True))

    def test_readme_bat_and_no_secrets(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for phrase in ("New API", "deepseek-flash", "glm-4", "python app.py", "wslc start new-api", ".venv"):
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
