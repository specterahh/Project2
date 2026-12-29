# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import challenge_lab as cl
from app import create_app


class HelperTests(unittest.TestCase):
    def test_parse_github_url(self):
        self.assertEqual(
            cl.parse_github_url("https://github.com/specterahh/Project2"),
            ("specterahh", "Project2"),
        )
        self.assertEqual(
            cl.parse_github_url("https://github.com/specterahh/Project2.git"),
            ("specterahh", "Project2"),
        )
        self.assertIsNone(cl.parse_github_url("https://gitlab.com/a/b"))
        self.assertIsNone(cl.parse_github_url(""))

    def test_skip_secrets_and_deps(self):
        skip, reason = cl._should_skip_path(".env")
        self.assertTrue(skip)
        self.assertTrue(("环境" in reason) or ("敏感" in reason) or ("配置" in reason), reason)
        skip, _ = cl._should_skip_path("node_modules/leftpad/index.js")
        self.assertTrue(skip)
        skip, _ = cl._should_skip_path("dist/bundle.js")
        self.assertTrue(skip)
        skip, _ = cl._should_skip_path("credentials.json")
        self.assertTrue(skip)
        skip, reason = cl._should_skip_path("src/app.py")
        self.assertFalse(skip)

    def test_source_selection(self):
        self.assertTrue(cl._is_source_or_doc("README.md"))
        self.assertTrue(cl._is_source_or_doc("app.py"))
        self.assertTrue(cl._is_source_or_doc("tests/test_app.py"))
        self.assertFalse(cl._is_source_or_doc("logo.png"))

    def test_challenges_and_dimensions(self):
        self.assertEqual(len(cl.list_challenges()), 3)
        self.assertEqual(len(cl.score_dimensions()), 5)
        self.assertIsNotNone(cl.get_challenge("cli-todo"))
        self.assertIsNone(cl.get_challenge("no-such"))


class FetchRepoTests(unittest.TestCase):
    def test_reject_invalid_url(self):
        with self.assertRaises(cl.ChallengeError):
            cl.fetch_public_repo("not-github")

    def test_reject_private_repo(self):
        def fake_json(url, token=None):
            if url.endswith("/repos/owner/secret"):
                return {"private": True, "default_branch": "main", "html_url": url}
            raise AssertionError(url)

        with mock.patch.object(cl, "_http_json", side_effect=fake_json):
            with self.assertRaisesRegex(cl.ChallengeError, "公开"):
                cl.fetch_public_repo("https://github.com/owner/secret")

    def test_file_limits_and_secret_skip(self):
        tree = {
            "tree": [
                {"type": "blob", "path": "README.md"},
                {"type": "blob", "path": ".env"},
                {"type": "blob", "path": "node_modules/x/index.js"},
                {"type": "blob", "path": "dist/out.js"},
                {"type": "blob", "path": "a.py"},
                {"type": "blob", "path": "b.py"},
                {"type": "blob", "path": "c.py"},
                {"type": "blob", "path": "d.py"},
            ]
        }

        def fake_json(url, token=None):
            if url.endswith("/repos/owner/demo"):
                return {
                    "private": False,
                    "default_branch": "main",
                    "html_url": "https://github.com/owner/demo",
                }
            if "/commits/" in url:
                return {"sha": "abc123deadbeef"}
            if "/git/trees/" in url:
                return tree
            raise AssertionError(url)

        def fake_text(url):
            return "print('hi')\n" * 10

        with mock.patch.object(cl, "_http_json", side_effect=fake_json), mock.patch.object(
            cl, "_http_text", side_effect=fake_text
        ):
            info = cl.fetch_public_repo(
                "https://github.com/owner/demo", max_files=2, max_chars=5000
            )
        self.assertEqual(info["commit_sha"], "abc123deadbeef")
        self.assertEqual(info["default_branch"], "main")
        self.assertLessEqual(len(info["files"]), 2)
        paths = [f["path"] for f in info["files"]]
        self.assertIn("README.md", paths)
        skipped_paths = {s["path"] for s in info["skipped"]}
        self.assertIn(".env", skipped_paths)
        self.assertIn("node_modules/x/index.js", skipped_paths)
        self.assertIn("dist/out.js", skipped_paths)


class StoreIsolationTests(unittest.TestCase):
    def setUp(self):
        self.store = cl.ChallengeStore(path=None)
        self.store.open()
        self.store.save_profile("admin", "甲", "1001")
        self.store.save_profile("operator", "乙", "1002")

    def _submit(self, user_id, challenge_id="cli-todo", source="print(1)\n"):
        def fake_fetch(url):
            raise AssertionError("should not fetch")

        def fake_review(ch, sub, info, scope):
            return {
                "mode": "ai",
                "summary": "ok",
                "dimensions": [
                    {"id": d["id"], "name": d["name"], "score": 8, "comment": "可以"}
                    for d in cl.SCORE_DIMENSIONS
                ],
                "suggestions": ["再补测试"],
                "scope": scope,
                "evaluated": True,
            }

        return self.store.create_submission(
            user_id=user_id,
            challenge_id=challenge_id,
            repo_url="",
            pasted_source=source,
            how_to_run="python app.py",
            known_issues="无",
            fetch_repo=fake_fetch,
            review_fn=fake_review,
        )

    def test_account_isolation(self):
        a = self._submit("admin")
        b = self._submit("operator", source="print(2)\n")
        admin_list = self.store.list_submissions("admin")
        op_list = self.store.list_submissions("operator")
        self.assertEqual([x["id"] for x in admin_list], [a["id"]])
        self.assertEqual([x["id"] for x in op_list], [b["id"]])
        self.assertIsNone(self.store.get_submission("admin", b["id"]))
        self.assertIsNotNone(self.store.get_submission("operator", b["id"]))

    def test_notification_after_review(self):
        sub = self._submit("admin")
        notes = self.store.list_notifications("admin")
        self.assertTrue(notes)
        self.assertEqual(notes[0]["submission_id"], sub["id"])
        self.assertFalse(notes[0]["read"])
        other = self.store.list_notifications("operator")
        self.assertEqual(other, [])
        marked = self.store.mark_notification_read("admin", notes[0]["id"])
        self.assertTrue(marked["read"])

    def test_portfolio_and_resubmit(self):
        first = self._submit("admin")
        second = self._submit("admin", source="print('v2')\n")
        records = self.store.list_submissions("admin")
        self.assertEqual(len(records), 2)
        port = self.store.portfolio("admin")
        self.assertEqual({x["id"] for x in port}, {first["id"], second["id"]})

    def test_profile_required(self):
        empty = cl.ChallengeStore(path=None)
        empty.open()
        with self.assertRaisesRegex(cl.ChallengeError, "姓名"):
            empty.create_submission(
                user_id="admin",
                challenge_id="cli-todo",
                pasted_source="x=1",
                fetch_repo=lambda url: {},
                review_fn=lambda *a, **k: {},
            )

    def test_demo_when_no_model(self):
        scope = {"note": "x"}
        review = cl._demo_review(cl.get_challenge("cli-todo"), scope)
        self.assertEqual(review["mode"], "demo")
        self.assertFalse(review["evaluated"])
        self.assertIn("不会评价", review["summary"])


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        ws = root / "workspace"
        ws.mkdir()
        self.app = create_app(
            workspace=ws,
            settings_path=root / "workspace_setting.json",
            store_path=root / "office_tasks.sqlite",
            models_path=root / "models.json",
        )
        self.client = self.app.test_client()
        # 填个人中心
        r = self.client.post(
            "/api/challenge/profile",
            json={"name": "测试学生", "student_id": "S001"},
        )
        self.assertTrue(r.get_json().get("ok"), r.get_json())

    def tearDown(self):
        self.tmp.cleanup()

    def test_meta_lists_three_challenges(self):
        data = self.client.get("/api/challenge/meta").get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["challenges"]), 3)
        self.assertEqual(len(data["dimensions"]), 5)

    def test_submit_pasted_and_notify(self):
        with mock.patch.object(cl, "_call_model_review") as review:
            review.return_value = {
                "mode": "ai",
                "summary": "评完",
                "dimensions": [
                    {"id": d["id"], "name": d["name"], "score": 7, "comment": ""}
                    for d in cl.SCORE_DIMENSIONS
                ],
                "suggestions": ["补 README"],
                "scope": {"executed_code": False},
                "evaluated": True,
            }
            # create_submission uses review_fn param from route; patch store method path via default
            with mock.patch.object(
                self.app.config["CHALLENGE"],
                "create_submission",
                wraps=self.app.config["CHALLENGE"].create_submission,
            ) as wrapped:
                # Force review_fn by patching module function used as default
                pass
            with mock.patch("challenge_lab._call_model_review", review):
                resp = self.client.post(
                    "/api/challenge/submit",
                    json={
                        "challenge_id": "text-stats",
                        "pasted_source": "def main():\n    print(1)\n",
                        "how_to_run": "python main.py file.txt",
                        "known_issues": "无测试",
                    },
                )
        body = resp.get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertIn(body["submission"]["status"], {"reviewed", "demo"})
        notes = self.client.get("/api/challenge/notifications").get_json()
        self.assertTrue(notes["ok"])
        self.assertTrue(notes["notifications"])

    def test_reject_bad_repo_via_api(self):
        resp = self.client.post(
            "/api/challenge/submit",
            json={"challenge_id": "cli-todo", "repo_url": "https://example.com/x/y"},
        )
        body = resp.get_json()
        self.assertFalse(body.get("ok"))
        self.assertIn("GitHub", body.get("error", ""))



FAKE_HOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/test-token-1234abcd"


def _ai_review(ch, sub, info, scope):
    return {
        "mode": "ai",
        "summary": "ok",
        "dimensions": [
            {"id": d["id"], "name": d["name"], "score": 8, "comment": "可以"}
            for d in cl.SCORE_DIMENSIONS
        ],
        "suggestions": ["再补测试"],
        "scope": scope,
        "evaluated": True,
    }


class LeftoverFixTests(unittest.TestCase):
    def setUp(self):
        self.store = cl.ChallengeStore(path=None)
        self.store.open()
        self.store.save_profile("admin", "甲", "1001")

    def test_status_label_chinese(self):
        self.assertEqual(cl.status_label("reviewed"), "已评审")
        self.assertEqual(cl.status_label("demo"), "演示")
        self.assertEqual(cl.status_label("reviewing"), "评审中")
        sub = self.store.create_submission(
            "admin", "cli-todo", pasted_source="print(1)", review_fn=_ai_review
        )
        self.assertEqual(sub["status_label"], "已评审")
        listed = self.store.list_submissions("admin")
        self.assertEqual(listed[0]["status_label"], "已评审")

        def demo_review(ch, sub_, info, scope):
            return cl._demo_review(ch, scope)

        demo = self.store.create_submission(
            "admin", "cli-todo", pasted_source="print(2)", review_fn=demo_review
        )
        self.assertEqual(demo["status"], "demo")
        self.assertEqual(demo["status_label"], "演示")

    def test_invalid_repo_message_plain(self):
        with self.assertRaises(cl.ChallengeError) as ctx:
            cl.fetch_public_repo("https://example.com/x/y")
        msg = str(ctx.exception)
        self.assertNotIn("例如", msg)
        self.assertIn("https://github.com/owner/repo", msg)

    def test_pasted_source_chars_counted(self):
        source = "def main():\n    print('hello')\n"
        sub = self.store.create_submission(
            "admin", "text-stats", pasted_source=source, review_fn=_ai_review
        )
        scope = sub["review"]["scope"]
        self.assertEqual(scope["chars_read"], len(source.strip()))
        self.assertIn("（粘贴的源码）", scope["files_read"])

    def test_old_pasted_record_chars_fixed_on_read(self):
        source = "print('old')\n"
        sub = self.store.create_submission(
            "admin", "text-stats", pasted_source=source, review_fn=_ai_review
        )
        raw = self.store._mem_subs[sub["id"]]
        raw["review"]["scope"]["chars_read"] = 0
        raw["review"]["scope"].pop("pasted_chars_counted", None)
        got = self.store.get_submission("admin", sub["id"])
        self.assertEqual(got["review"]["scope"]["chars_read"], len(source.strip()))
        again = self.store.get_submission("admin", sub["id"])
        self.assertEqual(again["review"]["scope"]["chars_read"], len(source.strip()))


class FeishuTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        ws = root / "workspace"
        ws.mkdir()
        self.root = root
        self.app = create_app(
            workspace=ws,
            settings_path=root / "workspace_setting.json",
            store_path=root / "office_tasks.sqlite",
            models_path=root / "models.json",
        )
        self.client = self.app.test_client()
        self.store = self.app.config["CHALLENGE"]
        self.client.post("/api/challenge/profile", json={"name": "测试学生", "student_id": "S001"})

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_and_mask(self):
        r = self.client.post(
            "/api/challenge/feishu", json={"webhook": FAKE_HOOK, "secret": "sec-xyz"}
        )
        body = r.get_json()
        self.assertTrue(body["ok"], body)
        f = body["feishu"]
        self.assertTrue(f["connected"])
        self.assertEqual(f["status_label"], "已连接")
        self.assertNotIn("test-token-1234abcd", json.dumps(body))
        self.assertIn("****abcd", f["webhook_masked"])
        self.assertTrue(f["has_secret"])
        self.assertNotIn("sec-xyz", json.dumps(body))
        got = self.client.get("/api/challenge/feishu").get_json()
        self.assertNotIn("test-token-1234abcd", json.dumps(got))
        self.assertNotIn("sec-xyz", json.dumps(got))
        # 再保存时留空，保留原来的地址和密钥
        again = self.client.post("/api/challenge/feishu", json={"webhook": "", "secret": ""}).get_json()
        self.assertTrue(again["ok"], again)
        self.assertTrue(again["feishu"]["has_secret"])
        off = self.client.post("/api/challenge/feishu/disconnect", json={}).get_json()
        self.assertEqual(off["feishu"]["status_label"], "未连接")
        self.assertFalse(off["feishu"]["connected"])

    def test_reject_invalid_webhook(self):
        for bad in (
            "https://example.com/open-apis/bot/v2/hook/abc",
            "http://open.feishu.cn/open-apis/bot/v2/hook/abc",
            "https://open.feishu.cn.evil.com/open-apis/bot/v2/hook/abc",
            "https://open.feishu.cn/other/abc",
            "not a url",
        ):
            r = self.client.post("/api/challenge/feishu", json={"webhook": bad})
            self.assertEqual(r.status_code, 400, bad)
            body = r.get_json()
            self.assertFalse(body["ok"])
            self.assertNotIn("例如", body["error"])
        self.assertFalse(self.client.get("/api/challenge/feishu").get_json()["feishu"]["connected"])
        ok = self.client.post(
            "/api/challenge/feishu",
            json={"webhook": "https://open.larksuite.com/open-apis/bot/v2/hook/abc123"},
        ).get_json()
        self.assertTrue(ok["ok"], ok)

    def _submit(self):
        with mock.patch("challenge_lab._call_model_review", side_effect=_ai_review):
            resp = self.client.post(
                "/api/challenge/submit",
                json={"challenge_id": "cli-todo", "pasted_source": "print(1)\n"},
            )
        body = resp.get_json()
        self.assertTrue(body.get("ok"), body)
        return body["submission"]

    def test_review_without_feishu_still_notifies_in_app(self):
        sub = self._submit()
        self.assertEqual(sub["feishu"]["status"], "none")
        notes = self.client.get("/api/challenge/notifications").get_json()["notifications"]
        self.assertTrue(notes)
        self.assertEqual(notes[0]["feishu_status"], "")

    def test_send_failure_and_retry(self):
        self.client.post("/api/challenge/feishu", json={"webhook": FAKE_HOOK})
        calls = []

        def failing(webhook, secret, text):
            calls.append(text)
            return False, "连不上飞书：timeout"

        with mock.patch.object(cl, "post_feishu", side_effect=failing):
            sub = self._submit()
        self.assertEqual(sub["status"], "reviewed")
        self.assertEqual(sub["feishu"]["status"], "failed")
        self.assertEqual(len(calls), 1)
        self.assertIn("命令行待办工具", calls[0])
        self.assertIn("测试学生", calls[0])
        self.assertIn("功能完整 8", calls[0])
        notes = self.client.get("/api/challenge/notifications").get_json()["notifications"]
        self.assertEqual(notes[0]["feishu_status"], "failed")
        self.assertEqual(notes[0]["feishu_label"], "飞书发送失败")
        state = self.client.get("/api/challenge/feishu").get_json()["feishu"]
        self.assertEqual(state["status_label"], "发送失败")

        sent = []

        def ok_send(webhook, secret, text):
            sent.append(text)
            return True, ""

        with mock.patch.object(cl, "post_feishu", side_effect=ok_send):
            r = self.client.post(
                "/api/challenge/notifications/" + notes[0]["id"] + "/feishu-retry", json={}
            )
        body = r.get_json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["delivery"]["status"], "sent")
        self.assertEqual(len(sent), 1)
        notes = self.client.get("/api/challenge/notifications").get_json()["notifications"]
        self.assertEqual(notes[0]["feishu_status"], "sent")
        state = self.client.get("/api/challenge/feishu").get_json()["feishu"]
        self.assertEqual(state["status_label"], "已连接")

    def test_test_message_failure(self):
        r = self.client.post("/api/challenge/feishu/test", json={})
        self.assertEqual(r.status_code, 400)
        self.client.post("/api/challenge/feishu", json={"webhook": FAKE_HOOK})
        with mock.patch.object(cl, "post_feishu", return_value=(False, "飞书返回错误（400）。")):
            body = self.client.post("/api/challenge/feishu/test", json={}).get_json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["sent"])
        self.assertEqual(body["feishu"]["status_label"], "发送失败")
        with mock.patch.object(cl, "post_feishu", return_value=(True, "")):
            body = self.client.post("/api/challenge/feishu/test", json={}).get_json()
        self.assertTrue(body["sent"])
        self.assertEqual(body["feishu"]["status_label"], "已连接")

    def test_feishu_errors_are_chinese(self):
        import io
        from urllib.error import HTTPError, URLError

        self.client.post("/api/challenge/feishu", json={"webhook": FAKE_HOOK})
        cases = [
            ({"code": 19021, "msg": "sign match fail or timestamp is not within one hour from current time"}, cl.FEISHU_SIGN_TIME_ERROR),
            ({"code": 1, "msg": "sign match fail"}, cl.FEISHU_SIGN_ERROR),
            ({"code": 1, "msg": "timestamp is not within one hour from current time"}, cl.FEISHU_TIME_ERROR),
            ({"code": 19001, "msg": "param invalid: incoming webhook access token invalid"}, cl.FEISHU_ADDRESS_ERROR),
            ({"code": 19024, "msg": "Key Words Not Found"}, cl.FEISHU_KEYWORD_ERROR),
            ({"code": 19022, "msg": "Ip Not Allowed"}, cl.FEISHU_NETWORK_LIMIT_ERROR),
            ({"code": 99999, "msg": "some unexpected error"}, cl.FEISHU_GENERIC_ERROR),
            ({"code": 99999}, cl.FEISHU_GENERIC_ERROR),
        ]
        for response, expected in cases:
            with self.subTest(response=response):
                opener = mock.MagicMock()
                opener.open.return_value.__enter__.return_value.read.return_value = json.dumps(response).encode()
                with mock.patch("urllib.request.build_opener", return_value=opener):
                    body = self.client.post("/api/challenge/feishu/test", json={}).get_json()
                self.assertFalse(body["sent"])
                self.assertEqual(body["error"], expected)
                self.assertEqual(body["feishu"]["last_error"], expected)
                self.assertNotRegex(body["error"], r"[A-Za-z]")

        opener = mock.MagicMock()
        opener.open.side_effect = HTTPError(
            FAKE_HOOK, 400, "Bad Request", {},
            io.BytesIO(json.dumps({"code": 19001, "msg": "invalid"}).encode()),
        )
        with mock.patch("urllib.request.build_opener", return_value=opener):
            self.assertEqual(cl.post_feishu(FAKE_HOOK, "", "test"), (False, cl.FEISHU_ADDRESS_ERROR))
        opener.open.side_effect = URLError("network is unreachable")
        with mock.patch("urllib.request.build_opener", return_value=opener):
            self.assertEqual(cl.post_feishu(FAKE_HOOK, "", "test"), (False, cl.FEISHU_CONNECTION_ERROR))

        bad = self.client.post("/api/challenge/feishu", json={"webhook": "https://example.com/hook"}).get_json()
        self.assertFalse(bad["ok"])
        self.assertNotRegex(bad["error"], r"[A-Za-z]")

    def test_previous_feishu_errors_are_chinese(self):
        self.client.post("/api/challenge/feishu", json={"webhook": FAKE_HOOK})
        with mock.patch.object(cl, "post_feishu", side_effect=RuntimeError("unexpected failure")):
            sub = self._submit()
        self.assertEqual(sub["feishu"]["error"], cl.FEISHU_GENERIC_ERROR)
        note = self.client.get("/api/challenge/notifications").get_json()["notifications"][0]
        old = "飞书拒绝了这条消息：sign match fail or timestamp is not within one hour from current time"
        self.store._set_note_feishu(note["id"], "failed", old)
        row = self.store._feishu_row("admin")
        row["last_error"] = old
        self.store._feishu_write("admin", row)
        self.assertEqual(self.client.get("/api/challenge/feishu").get_json()["feishu"]["last_error"], cl.FEISHU_SIGN_TIME_ERROR)
        notes = self.client.get("/api/challenge/notifications").get_json()["notifications"]
        self.assertEqual(notes[0]["feishu_error"], cl.FEISHU_SIGN_TIME_ERROR)
        with mock.patch.object(cl, "post_feishu", return_value=(False, "unknown failure")):
            retry = self.client.post("/api/challenge/notifications/" + note["id"] + "/feishu-retry", json={}).get_json()
        self.assertEqual(retry["delivery"]["error"], cl.FEISHU_GENERIC_ERROR)
        with mock.patch.object(cl, "post_feishu", return_value=(True, "")):
            retry = self.client.post("/api/challenge/notifications/" + note["id"] + "/feishu-retry", json={}).get_json()
        self.assertEqual(retry["delivery"]["status"], "sent")

    def test_status_label_via_api(self):
        self._submit()
        items = self.client.get("/api/challenge/submissions").get_json()["submissions"]
        self.assertEqual(items[0]["status_label"], "已评审")

    def test_pasted_chars_via_api(self):
        source = "x = 1\ny = 2\n"
        with mock.patch("challenge_lab._call_model_review", side_effect=_ai_review):
            body = self.client.post(
                "/api/challenge/submit",
                json={"challenge_id": "text-stats", "pasted_source": source},
            ).get_json()
        self.assertEqual(body["submission"]["review"]["scope"]["chars_read"], len(source.strip()))


if __name__ == "__main__":
    unittest.main()
