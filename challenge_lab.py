# -*- coding: utf-8 -*-
"""学生 Challenge 提交与 AI 静态评审。

对照导师给的学生流程：选任务、看要求与评分标准、提交公开仓库或源码、
看五维评分与改进建议及评审范围、在提交记录与作品集回顾、评审完成后站内通知。
本模块里的 3 个 Challenge 正文是为本功能编写的练习题，不是从外部评测站页面抄来的。
不运行提交的代码。飞书群机器人可在页面「通知」里连接。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse, urlunparse
from urllib.request import Request, urlopen

CHALLENGE_DB = "challenge_lab.sqlite"
MAX_FILES = 12
MAX_CHARS = 80_000
GITHUB_TIMEOUT = 25

# 五个评分维度：按练习题常见评分点自拟，不是外部站点原文。
SCORE_DIMENSIONS = (
    {"id": "function", "name": "功能完整"},
    {"id": "structure", "name": "代码结构"},
    {"id": "readability", "name": "可读性"},
    {"id": "docs_tests", "name": "测试与启动说明"},
    {"id": "safety", "name": "规范与安全"},
)

# 3 个 Challenge：为本功能编写，参考站当时打不开，未抄外部题面。
CHALLENGES = (
    {
        "id": "cli-todo",
        "name": "命令行待办工具",
        "summary": "用任意语言做一个本地待办命令行小工具。",
        "requirements": (
            "必须支持：添加一条待办、列出全部待办、把某一条标为完成、删除某一条。\n"
            "待办至少保存到本地文件，关闭程序再打开后数据还在。\n"
            "提供 README，写明如何安装依赖（如有）、如何启动、如何手动测这四类操作。\n"
            "不要依赖需要付费账号的云服务。"
        ),
        "rubric": (
            "功能完整：四类操作都能用，重启后数据仍在。\n"
            "代码结构：入口、存储、命令解析分开，职责清楚。\n"
            "可读性：命名清楚，关键步骤有简短注释或文档字符串。\n"
            "测试与启动说明：README 能按步骤跑通；有自动化测试更好。\n"
            "规范与安全：不把密钥写进仓库；输入异常时有明确提示。"
        ),
    },
    {
        "id": "http-health",
        "name": "HTTP 健康检查脚本",
        "summary": "检查一组 URL 是否可访问并输出结果。",
        "requirements": (
            "从命令行或配置文件读取若干 URL。\n"
            "对每个地址发 HTTP GET（或 HEAD），记录状态码和耗时。\n"
            "把结果打印成表格或写入 CSV/JSON。\n"
            "某个地址失败时继续检查其余地址，最后给出成功/失败汇总。\n"
            "README 写明如何启动和如何测通、测失败两种情况。"
        ),
        "rubric": (
            "功能完整：多 URL、状态码、耗时、失败汇总都有。\n"
            "代码结构：请求、计时、汇总、输出分层清楚。\n"
            "可读性：输出字段含义一眼能懂。\n"
            "测试与启动说明：README 完整；有针对超时或非 2xx 的测试更好。\n"
            "规范与安全：超时有上限；不把私有 Token 写死在代码里。"
        ),
    },
    {
        "id": "text-stats",
        "name": "简易文本统计",
        "summary": "统计一个文本文件的行数、词数和字符数。",
        "requirements": (
            "接收一个本地文本文件路径作为输入。\n"
            "输出行数、词数、字符数（含空格与不含空格各报一次，或在说明里写清口径）。\n"
            "文件不存在或不是文本时给出明确错误信息，进程退出码非 0。\n"
            "README 写明启动命令和两个例子：正常文件、缺失文件。"
        ),
        "rubric": (
            "功能完整：三项统计正确，错误路径有提示。\n"
            "代码结构：读文件与统计分开，便于单测。\n"
            "可读性：统计口径在 README 或注释里写清。\n"
            "测试与启动说明：有可照做的命令；带测试更佳。\n"
            "规范与安全：大文件有合理处理或说明上限；路径不任意执行。"
        ),
    },
)

SKIP_DIR_NAMES = {
    ".git",
    ".svn",
    ".hg",
    "node_modules",
    "vendor",
    "venv",
    ".venv",
    "dist",
    "build",
    "out",
    "target",
    "coverage",
    "__pycache__",
    ".next",
    ".cache",
    "eggs",
    ".eggs",
    "site-packages",
}

SKIP_FILE_NAMES = {
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    "credentials.json",
    "credentials.yml",
    "credentials.yaml",
    "secrets.json",
    "secrets.yml",
    "secrets.yaml",
    "id_rsa",
    "id_ed25519",
    ".npmrc",
    ".pypirc",
}

SKIP_FILE_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".7z",
    ".woff",
    ".woff2",
    ".ttf",
)

SOURCE_SUFFIXES = (
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".java",
    ".go",
    ".rs",
    ".c",
    ".cc",
    ".cpp",
    ".h",
    ".hpp",
    ".cs",
    ".rb",
    ".php",
    ".swift",
    ".kt",
    ".kts",
    ".scala",
    ".sh",
    ".bash",
    ".ps1",
    ".bat",
    ".cmd",
    ".sql",
    ".r",
    ".m",
    ".mm",
    ".vue",
    ".svelte",
)

DOC_NAMES = {
    "readme",
    "readme.md",
    "readme.txt",
    "readme.rst",
    "changelog.md",
    "license",
    "license.md",
    "license.txt",
}

TEST_HINTS = ("test", "tests", "spec", "__tests__")


class ChallengeError(Exception):
    pass


def _now_label() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _new_id(prefix: str = "sub") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def list_challenges() -> list[dict]:
    return [dict(c) for c in CHALLENGES]


def get_challenge(challenge_id: str) -> dict | None:
    for item in CHALLENGES:
        if item["id"] == challenge_id:
            return dict(item)
    return None


def score_dimensions() -> list[dict]:
    return [dict(d) for d in SCORE_DIMENSIONS]


def parse_github_url(url: str) -> tuple[str, str] | None:
    text = (url or "").strip()
    if not text:
        return None
    if text.startswith("git@"):
        # git@github.com:owner/repo.git
        m = re.match(r"git@github\.com:([^/]+)/([^/]+?)(?:\.git)?$", text)
        if not m:
            return None
        return m.group(1), m.group(2)
    if not re.match(r"^https?://", text, re.I):
        text = "https://" + text
    parsed = urlparse(text)
    host = (parsed.netloc or "").lower()
    if host not in {"github.com", "www.github.com"}:
        return None
    parts = [p for p in (parsed.path or "").split("/") if p]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo:
        return None
    return owner, repo


def _should_skip_path(path: str) -> tuple[bool, str]:
    norm = path.replace("\\", "/").strip("/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return True, "空路径"
    for part in parts[:-1]:
        if part in SKIP_DIR_NAMES or part.endswith(".egg-info"):
            return True, f"依赖或构建目录：{part}"
    name = parts[-1]
    lower = name.lower()
    if lower in SKIP_FILE_NAMES or name in SKIP_FILE_NAMES:
        return True, f"敏感或配置文件：{name}"
    if lower.startswith(".env"):
        return True, f"环境配置：{name}"
    for suf in SKIP_FILE_SUFFIXES:
        if lower.endswith(suf):
            return True, f"跳过类型：{suf}"
    return False, ""


def _is_source_or_doc(path: str) -> bool:
    norm = path.replace("\\", "/").lower()
    name = norm.rsplit("/", 1)[-1]
    if name in DOC_NAMES or name.startswith("readme"):
        return True
    if any(f"/{hint}/" in f"/{norm}/" or name.startswith("test_") or name.endswith("_test.py") or ".test." in name or ".spec." in name for hint in TEST_HINTS):
        # test-like path still needs a source suffix or be markdown-ish
        if name.endswith(SOURCE_SUFFIXES) or name.endswith((".md", ".txt", ".rst")):
            return True
    if name.endswith(SOURCE_SUFFIXES):
        return True
    if name.endswith((".md", ".txt", ".rst")) and ("readme" in name or "test" in name):
        return True
    return False


def _http_json(url: str, token: str | None = None) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "office-assistant-challenge-lab",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(url, headers=headers, method="GET")
    try:
        with urlopen(req, timeout=GITHUB_TIMEOUT) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return json.loads(body)
    except HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:  # noqa: BLE001
            detail = str(exc)
        if exc.code == 404:
            raise ChallengeError("找不到这个仓库，或仓库不是公开的。") from exc
        if exc.code == 403:
            raise ChallengeError("GitHub 接口暂时不可用或触发了访问限制，请稍后再试。") from exc
        raise ChallengeError(f"读取 GitHub 失败（{exc.code}）。{detail}") from exc
    except URLError as exc:
        raise ChallengeError(f"连不上 GitHub：{exc.reason}") from exc


def _encode_url(url: str) -> str:
    parsed = urlparse(url)
    path = quote(parsed.path, safe="/")
    query = quote(parsed.query, safe="=&%") if parsed.query else ""
    return urlunparse((parsed.scheme, parsed.netloc, path, "", query, ""))


def _http_text(url: str) -> str:
    encoded = _encode_url(url)
    req = Request(encoded, headers={"User-Agent": "office-assistant-challenge-lab"}, method="GET")
    try:
        with urlopen(req, timeout=GITHUB_TIMEOUT) as resp:
            raw = resp.read()
    except HTTPError as exc:
        raise ChallengeError(f"读取文件失败（{exc.code}）") from exc
    except URLError as exc:
        raise ChallengeError(f"读取文件失败：{exc.reason}") from exc
    except UnicodeEncodeError as exc:
        raise ChallengeError("读取文件失败：路径含无法编码的字符") from exc
    return raw.decode("utf-8", errors="replace")


def fetch_public_repo(url: str, max_files: int = MAX_FILES, max_chars: int = MAX_CHARS) -> dict:
    """拉取公开仓库默认分支固定提交下的源码/测试/README，不做代码执行。"""
    parsed = parse_github_url(url)
    if not parsed:
        raise ChallengeError("请填写 GitHub 公开仓库链接，格式为 https://github.com/owner/repo")
    owner, repo = parsed
    meta = _http_json(f"https://api.github.com/repos/{owner}/{repo}")
    if meta.get("private"):
        raise ChallengeError("只接受公开仓库，这个仓库是私有的。")
    default_branch = meta.get("default_branch") or "main"
    commit = _http_json(f"https://api.github.com/repos/{owner}/{repo}/commits/{default_branch}")
    sha = (commit.get("sha") or "").strip()
    if not sha:
        raise ChallengeError("读不到默认分支的提交版本。")
    tree_data = _http_json(
        f"https://api.github.com/repos/{owner}/{repo}/git/trees/{sha}?recursive=1"
    )
    entries = tree_data.get("tree") or []
    skipped: list[dict] = []
    candidates: list[str] = []
    for entry in entries:
        if entry.get("type") != "blob":
            continue
        path = entry.get("path") or ""
        skip, reason = _should_skip_path(path)
        if skip:
            skipped.append({"path": path, "reason": reason})
            continue
        if not _is_source_or_doc(path):
            skipped.append({"path": path, "reason": "不是源码、测试或 README"})
            continue
        candidates.append(path)

    def rank(path: str) -> tuple[int, str]:
        lower = path.lower()
        name = lower.rsplit("/", 1)[-1]
        score = 50
        if name.startswith("readme"):
            score = 0
        elif any(h in lower for h in TEST_HINTS):
            score = 10
        elif name in {"main.py", "app.py", "index.js", "index.ts", "main.go", "main.rs"}:
            score = 5
        return score, lower

    candidates.sort(key=rank)
    files: list[dict] = []
    total_chars = 0
    truncated_by_limit = False
    for path in candidates:
        if len(files) >= max_files:
            skipped.append({"path": path, "reason": f"已达文件上限 {max_files}"})
            truncated_by_limit = True
            continue
        raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{sha}/{path}"
        try:
            text = _http_text(raw_url)
        except ChallengeError as exc:
            skipped.append({"path": path, "reason": str(exc)})
            continue
        if total_chars >= max_chars:
            skipped.append({"path": path, "reason": f"已达字符上限 {max_chars}"})
            truncated_by_limit = True
            continue
        remain = max_chars - total_chars
        clipped = text[:remain]
        if len(text) > remain:
            skipped.append({"path": path, "reason": "内容超过剩余字符配额，已截断"})
            truncated_by_limit = True
        files.append({"path": path, "content": clipped, "chars": len(clipped)})
        total_chars += len(clipped)

    return {
        "owner": owner,
        "repo": repo,
        "html_url": meta.get("html_url") or f"https://github.com/{owner}/{repo}",
        "default_branch": default_branch,
        "commit_sha": sha,
        "files": files,
        "skipped": skipped[:200],
        "files_read": len(files),
        "chars_read": total_chars,
        "max_files": max_files,
        "max_chars": max_chars,
        "truncated_by_limit": truncated_by_limit,
        "private": False,
    }


def _load_env_file() -> None:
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


def model_available() -> bool:
    _load_env_file()
    return bool((os.environ.get("NEWAPI_API_KEY") or "").strip())


def _demo_review(challenge: dict, scope: dict) -> dict:
    dims = []
    for d in SCORE_DIMENSIONS:
        dims.append({"id": d["id"], "name": d["name"], "score": 0, "comment": "演示结果，未评价提交内容"})
    return {
        "mode": "demo",
        "summary": "当前未配置可用模型，这是固定演示结果。它不会评价你提交的代码。",
        "dimensions": dims,
        "suggestions": [
            "配置本机 New API 后重新提交，可获得真实评审。",
            "提交前写清如何启动和测试。",
            "已知问题请主动写上。",
        ],
        "scope": scope,
        "evaluated": False,
    }


def _build_scope(submission: dict, repo_info: dict | None) -> dict:
    scope = {
        "challenge_id": submission.get("challenge_id"),
        "challenge_name": submission.get("challenge_name"),
        "commit_sha": "",
        "default_branch": "",
        "repo_url": submission.get("repo_url") or "",
        "files_read": [],
        "skipped": [],
        "chars_read": 0,
        "max_files": MAX_FILES,
        "max_chars": MAX_CHARS,
        "has_pasted_source": bool((submission.get("pasted_source") or "").strip()),
        "executed_code": False,
        "note": "仅静态阅读，不运行提交的代码。",
    }
    if repo_info:
        scope["commit_sha"] = repo_info.get("commit_sha") or ""
        scope["default_branch"] = repo_info.get("default_branch") or ""
        scope["files_read"] = [f["path"] for f in repo_info.get("files") or []]
        scope["skipped"] = repo_info.get("skipped") or []
        scope["chars_read"] = repo_info.get("chars_read") or 0
    if scope["has_pasted_source"]:
        pasted = (submission.get("pasted_source") or "").strip()
        scope["files_read"] = list(scope["files_read"]) + ["（粘贴的源码）"]
        scope["pasted_chars"] = len(pasted)
        scope["chars_read"] = int(scope.get("chars_read") or 0) + len(pasted)
        scope["pasted_chars_counted"] = True
    return scope


def _call_model_review(challenge: dict, submission: dict, repo_info: dict | None, scope: dict) -> dict:
    _load_env_file()
    key = (os.environ.get("NEWAPI_API_KEY") or "").strip()
    if not key:
        return _demo_review(challenge, scope)

    from openai import OpenAI

    base = (os.environ.get("NEWAPI_BASE_URL") or "http://127.0.0.1:3000/v1").strip().rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    model = (os.environ.get("NEWAPI_MODEL") or "deepseek-flash").strip()
    client = OpenAI(base_url=base, api_key=key, timeout=90, max_retries=0)

    file_blocks = []
    if repo_info:
        for f in repo_info.get("files") or []:
            file_blocks.append(f"### {f['path']}\n{f['content']}")
    pasted = (submission.get("pasted_source") or "").strip()
    if pasted:
        file_blocks.append("### 粘贴的源码\n" + pasted[:20000])

    dim_names = "、".join(d["name"] for d in SCORE_DIMENSIONS)
    prompt = (
        "你是课程作业的静态代码评审助手。只根据提供的材料打分和建议，不要假设你运行过代码。\n"
        f"Challenge：{challenge['name']}\n"
        f"功能要求：\n{challenge['requirements']}\n"
        f"评分标准：\n{challenge['rubric']}\n"
        f"启动与测试说明：\n{submission.get('how_to_run') or '（未填）'}\n"
        f"已知问题：\n{submission.get('known_issues') or '（未填）'}\n"
        f"五个评分维度（每项 0-10 分）：{dim_names}\n"
        "请只输出一个 JSON 对象，字段为：\n"
        'summary(string), dimensions(array of {id,name,score,comment}), suggestions(array of string)。\n'
        "dimensions 必须正好覆盖这五个维度，id 使用："
        + ", ".join(d["id"] for d in SCORE_DIMENSIONS)
        + "。\n材料如下：\n"
        + "\n\n".join(file_blocks[:20])
    )
    try:
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "你做静态代码评审，只返回 JSON。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
        )
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if key:
            text = text.replace(key, "***")
        # 模型失败时给明确演示标注，不假装评过
        demo = _demo_review(challenge, scope)
        demo["summary"] = f"模型调用失败，改为演示结果（未评价提交）。原因：{text[:200]}"
        return demo

    content = ""
    if response.choices:
        content = response.choices[0].message.content or ""
    data = _extract_json(content) or {}
    dims_in = data.get("dimensions") if isinstance(data.get("dimensions"), list) else []
    by_id = {str(d.get("id") or ""): d for d in dims_in if isinstance(d, dict)}
    by_name = {str(d.get("name") or ""): d for d in dims_in if isinstance(d, dict)}
    dims = []
    for d in SCORE_DIMENSIONS:
        hit = by_id.get(d["id"]) or by_name.get(d["name"]) or {}
        try:
            score = int(hit.get("score", 0))
        except (TypeError, ValueError):
            score = 0
        score = max(0, min(10, score))
        dims.append(
            {
                "id": d["id"],
                "name": d["name"],
                "score": score,
                "comment": str(hit.get("comment") or "")[:300],
            }
        )
    suggestions = data.get("suggestions") if isinstance(data.get("suggestions"), list) else []
    suggestions = [str(s)[:300] for s in suggestions if str(s).strip()][:12]
    if not suggestions:
        suggestions = ["补充启动和测试说明后重新提交。", "把已知问题写清楚。"]
    return {
        "mode": "ai",
        "summary": str(data.get("summary") or "评审完成")[:500],
        "dimensions": dims,
        "suggestions": suggestions,
        "scope": scope,
        "evaluated": True,
        "model": getattr(response, "model", None) or model,
    }


def _extract_json(text: str) -> dict | None:
    body = (text or "").strip()
    if not body:
        return None
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", body, re.S)
    if fence:
        body = fence.group(1)
    else:
        start = body.find("{")
        end = body.rfind("}")
        if start >= 0 and end > start:
            body = body[start : end + 1]
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


STATUS_LABELS = {
    "reviewed": "已评审",
    "demo": "演示",
    "reviewing": "评审中",
}


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status or "", "未知")


FEISHU_HOSTS = {"open.feishu.cn", "open.larksuite.com"}
FEISHU_HOOK_PREFIX = "/open-apis/bot/v2/hook/"
FEISHU_TIMEOUT = 10
FEISHU_STATUS_LABELS = {
    "": "未连接",
    "connected": "已连接",
    "failed": "发送失败",
}


def validate_feishu_webhook(url: str) -> str:
    text = (url or "").strip()
    if not text:
        raise ChallengeError("请填写飞书机器人地址。")
    try:
        parsed = urlparse(text)
        port = parsed.port
    except ValueError as exc:
        raise ChallengeError("飞书机器人地址格式不对，请重新复制完整地址。") from exc
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in FEISHU_HOSTS or port not in (None, 443):
        raise ChallengeError("这个地址不是飞书机器人的地址，请到飞书群的机器人设置里复制完整地址。")
    if parsed.username or parsed.password:
        raise ChallengeError("飞书机器人地址格式不对，请重新复制完整地址。")
    path = parsed.path or ""
    token = path[len(FEISHU_HOOK_PREFIX):] if path.startswith(FEISHU_HOOK_PREFIX) else ""
    if not token or "/" in token.strip("/"):
        raise ChallengeError("飞书机器人地址不完整，请复制群机器人设置里的完整地址。")
    return f"https://{host}{path}"


def mask_feishu_webhook(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    token = (parsed.path or "").rsplit("/", 1)[-1]
    tail = token[-4:] if len(token) > 4 else ""
    return f"https://{parsed.hostname}{FEISHU_HOOK_PREFIX}****{tail}"


def feishu_sign(timestamp: str, secret: str) -> str:
    string_to_sign = timestamp + chr(10) + secret
    digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


class _NoRedirect(__import__("urllib.request", fromlist=["HTTPRedirectHandler"]).HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


FEISHU_GENERIC_ERROR = "飞书没有发送成功，请检查机器人设置后再试。"
FEISHU_SIGN_ERROR = "飞书签名校验没通过，请核对机器人安全设置里的密钥，重新填写并保存。"
FEISHU_TIME_ERROR = "这台电脑的时间和飞书的时间不一致，请校准电脑的日期和时间后再试。"
FEISHU_SIGN_TIME_ERROR = "飞书签名校验没通过，请核对填写的密钥，并检查这台电脑的日期和时间是否准确。"
FEISHU_ADDRESS_ERROR = "飞书机器人地址无效，请到飞书群的机器人设置里重新复制完整地址并保存。"
FEISHU_KEYWORD_ERROR = "消息没有包含飞书机器人要求的关键词，请检查机器人的安全设置。"
FEISHU_NETWORK_LIMIT_ERROR = "飞书机器人限制了可发送消息的网络，请检查机器人的安全设置。"
FEISHU_BUSY_ERROR = "消息发送得太频繁，请稍后再试。"
FEISHU_DISABLED_ERROR = "飞书机器人已停用，请在飞书群里检查这个机器人。"
FEISHU_TIMEOUT_ERROR = "连接飞书超时，请检查网络后再试。"
FEISHU_CONNECTION_ERROR = "连不上飞书，请检查网络后再试。"
FEISHU_UNKNOWN_RESPONSE = "飞书返回的内容无法识别。"


def feishu_error_text(message: Any, code: Any = None) -> str:
    """把飞书的失败原因换成中文，不向用户显示原文。"""
    text = str(message or "").strip()
    if not text and code is None:
        return FEISHU_GENERIC_ERROR
    known = {
        FEISHU_GENERIC_ERROR, FEISHU_SIGN_ERROR, FEISHU_TIME_ERROR,
        FEISHU_SIGN_TIME_ERROR, FEISHU_ADDRESS_ERROR, FEISHU_KEYWORD_ERROR,
        FEISHU_NETWORK_LIMIT_ERROR, FEISHU_BUSY_ERROR, FEISHU_DISABLED_ERROR,
        FEISHU_TIMEOUT_ERROR, FEISHU_CONNECTION_ERROR, FEISHU_UNKNOWN_RESPONSE,
        "还没有连接飞书。",
    }
    if code is None and text in known:
        return text
    low = text.lower()
    c = str(code) if code is not None else ""
    if c == "19024" or "key words" in low or "keyword" in low:
        return FEISHU_KEYWORD_ERROR
    if c == "19022" or "ip not allowed" in low:
        return FEISHU_NETWORK_LIMIT_ERROR
    if c in ("11232", "429") or "frequency" in low or "too many" in low or "rate limit" in low:
        return FEISHU_BUSY_ERROR
    if c == "19007" or "bot not enabled" in low:
        return FEISHU_DISABLED_ERROR
    has_sign = bool(re.search(r"\bsign|\bsignature|签名", low))
    has_time = "timestamp" in low or "时间戳" in low
    if has_sign and has_time:
        return FEISHU_SIGN_TIME_ERROR
    if has_time:
        return FEISHU_TIME_ERROR
    if has_sign:
        return FEISHU_SIGN_ERROR
    if c == "19021":
        return FEISHU_SIGN_TIME_ERROR
    if c == "19001" or any(
        word in low for word in ("access token", "webhook", "invalid hook", "hook not", "token invalid")
    ):
        return FEISHU_ADDRESS_ERROR
    http = re.fullmatch(r"飞书返回错误（(\d+)）。", text)
    if http:
        status = http.group(1)
        if status in ("404", "410"):
            return FEISHU_ADDRESS_ERROR
        if status == "429":
            return FEISHU_BUSY_ERROR
        return FEISHU_GENERIC_ERROR
    if text.startswith("连不上飞书") or any(
        word in low for word in ("timed out", "timeout", "connection", "getaddrinfo")
    ):
        if "timeout" in low or "timed out" in low:
            return FEISHU_TIMEOUT_ERROR
        return FEISHU_CONNECTION_ERROR
    return FEISHU_GENERIC_ERROR


def post_feishu(webhook: str, secret: str, text: str) -> tuple[bool, str]:
    """向飞书群机器人发一条文本。返回 (是否成功, 失败原因)。失败原因里不含 webhook 和密钥。"""
    from urllib.request import build_opener

    payload: dict[str, Any] = {"msg_type": "text", "content": {"text": text}}
    if secret:
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = feishu_sign(ts, secret)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = Request(
        webhook,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    opener = build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=FEISHU_TIMEOUT) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            detail = None
        finally:
            exc.close()
        if isinstance(detail, dict):
            detail_code = detail.get("code", detail.get("StatusCode"))
            detail_msg = detail.get("msg") or detail.get("StatusMessage") or ""
            translated = feishu_error_text(detail_msg, detail_code)
            if translated != FEISHU_GENERIC_ERROR:
                return False, translated
        return False, feishu_error_text(f"飞书返回错误（{exc.code}）。")
    except (URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            return False, FEISHU_TIMEOUT_ERROR
        return False, FEISHU_CONNECTION_ERROR
    except Exception:  # noqa: BLE001
        return False, FEISHU_GENERIC_ERROR
    try:
        result = json.loads(body) if body.strip() else {}
    except ValueError:
        return False, "飞书返回的内容无法识别。"
    if not isinstance(result, dict):
        return False, "飞书返回的内容无法识别。"
    code = result.get("code", result.get("StatusCode"))
    if code in (0, "0"):
        return True, ""
    msg = str(result.get("msg") or result.get("StatusMessage") or "").strip()
    if secret:
        msg = msg.replace(secret, "***")
    if webhook:
        msg = msg.replace(webhook, "***")
    return False, feishu_error_text(msg, code)


def build_feishu_text(submission: dict) -> str:
    review = submission.get("review") or {}
    dims = review.get("dimensions") or []
    parts = []
    total = 0
    for d in dims:
        try:
            score = int(d.get("score") or 0)
        except (TypeError, ValueError):
            score = 0
        total += score
        parts.append(f"{d.get('name')} {score}")
    lines = [
        "Challenge 评审完成",
        f"Challenge：{submission.get('challenge_name') or ''}",
        f"学生：{submission.get('student_name') or ''}",
    ]
    if review.get("mode") == "demo":
        lines.append("结果：演示，未评价提交内容")
    elif parts:
        lines.append(f"评分：{'，'.join(parts)}（合计 {total}/{10 * len(parts)}）")
    lines.append("详细评分和改进建议请在办公助手的提交记录或我的作品集中查看。")
    return chr(10).join(lines)


@dataclass
class ChallengeStore:
    path: Path | None
    _lock: threading.RLock = field(default_factory=threading.RLock)
    error: str = ""
    _mem_profiles: dict = field(default_factory=dict)
    _mem_subs: dict = field(default_factory=dict)
    _mem_notes: list = field(default_factory=list)
    _mem_feishu: dict = field(default_factory=dict)

    def open(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._session() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS profiles ("
                    "user_id TEXT PRIMARY KEY, name TEXT NOT NULL, student_id TEXT NOT NULL, "
                    "updated_at TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS submissions ("
                    "id TEXT PRIMARY KEY, user_id TEXT NOT NULL, challenge_id TEXT NOT NULL, "
                    "created_at TEXT NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS notifications ("
                    "id TEXT PRIMARY KEY, user_id TEXT NOT NULL, submission_id TEXT NOT NULL, "
                    "created_at TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, "
                    "read INTEGER NOT NULL)"
                )
                cols = {r[1] for r in conn.execute("PRAGMA table_info(notifications)").fetchall()}
                if "feishu_status" not in cols:
                    conn.execute(
                        "ALTER TABLE notifications ADD COLUMN feishu_status TEXT NOT NULL DEFAULT ''"
                    )
                if "feishu_error" not in cols:
                    conn.execute(
                        "ALTER TABLE notifications ADD COLUMN feishu_error TEXT NOT NULL DEFAULT ''"
                    )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS feishu_settings ("
                    "user_id TEXT PRIMARY KEY, webhook TEXT NOT NULL, secret TEXT NOT NULL, "
                    "status TEXT NOT NULL, last_error TEXT NOT NULL, updated_at TEXT NOT NULL)"
                )
        except (OSError, sqlite3.DatabaseError) as exc:
            self.error = f"Challenge 数据读不了：{exc}"

    @contextmanager
    def _session(self):
        assert self.path is not None
        conn = sqlite3.connect(self.path, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_profile(self, user_id: str) -> dict:
        user_id = (user_id or "").strip() or "admin"
        with self._lock:
            if self.path is None:
                row = self._mem_profiles.get(user_id)
                if not row:
                    return {"user_id": user_id, "name": "", "student_id": "", "updated_at": ""}
                return dict(row)
            with self._session() as conn:
                hit = conn.execute(
                    "SELECT user_id, name, student_id, updated_at FROM profiles WHERE user_id=?",
                    (user_id,),
                ).fetchone()
            if not hit:
                return {"user_id": user_id, "name": "", "student_id": "", "updated_at": ""}
            return {
                "user_id": hit[0],
                "name": hit[1],
                "student_id": hit[2],
                "updated_at": hit[3],
            }

    def save_profile(self, user_id: str, name: str, student_id: str) -> dict:
        user_id = (user_id or "").strip() or "admin"
        name = (name or "").strip()
        student_id = (student_id or "").strip()
        if not name:
            raise ChallengeError("请填写姓名。")
        if not student_id:
            raise ChallengeError("请填写学号。")
        if len(name) > 40:
            raise ChallengeError("姓名太长。")
        if len(student_id) > 40:
            raise ChallengeError("学号太长。")
        row = {
            "user_id": user_id,
            "name": name,
            "student_id": student_id,
            "updated_at": _now_label(),
        }
        with self._lock:
            if self.path is None:
                self._mem_profiles[user_id] = dict(row)
                return dict(row)
            with self._session() as conn:
                conn.execute(
                    "INSERT INTO profiles (user_id, name, student_id, updated_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, "
                    "student_id=excluded.student_id, updated_at=excluded.updated_at",
                    (row["user_id"], row["name"], row["student_id"], row["updated_at"]),
                )
        return dict(row)

    def list_submissions(self, user_id: str) -> list[dict]:
        user_id = (user_id or "").strip() or "admin"
        with self._lock:
            rows: list[dict] = []
            if self.path is None:
                rows = [dict(v) for v in self._mem_subs.values() if v.get("user_id") == user_id]
            else:
                with self._session() as conn:
                    raw = conn.execute(
                        "SELECT payload FROM submissions WHERE user_id=? ORDER BY rowid DESC",
                        (user_id,),
                    ).fetchall()
                rows = [json.loads(r[0]) for r in raw]
        # 列表不带大段源码
        out = []
        for row in rows:
            out.append(self._public_submission(row, include_source=False))
        return out

    def get_submission(self, user_id: str, submission_id: str) -> dict | None:
        user_id = (user_id or "").strip() or "admin"
        with self._lock:
            row = None
            if self.path is None:
                row = self._mem_subs.get(submission_id)
            else:
                with self._session() as conn:
                    hit = conn.execute(
                        "SELECT payload FROM submissions WHERE id=?", (submission_id,)
                    ).fetchone()
                row = json.loads(hit[0]) if hit else None
            if not row or row.get("user_id") != user_id:
                return None
            return self._public_submission(row, include_source=True)

    def portfolio(self, user_id: str) -> list[dict]:
        items = self.list_submissions(user_id)
        return [i for i in items if i.get("status") in {"reviewed", "demo"}]

    def list_notifications(self, user_id: str) -> list[dict]:
        user_id = (user_id or "").strip() or "admin"
        with self._lock:
            if self.path is None:
                rows = [dict(n) for n in self._mem_notes if n.get("user_id") == user_id]
            else:
                with self._session() as conn:
                    raw = conn.execute(
                        "SELECT id, user_id, submission_id, created_at, title, body, read, "
                        "feishu_status, feishu_error "
                        "FROM notifications WHERE user_id=? ORDER BY rowid DESC LIMIT 50",
                        (user_id,),
                    ).fetchall()
                rows = [
                    {
                        "id": r[0],
                        "user_id": r[1],
                        "submission_id": r[2],
                        "created_at": r[3],
                        "title": r[4],
                        "body": r[5],
                        "read": bool(r[6]),
                        "feishu_status": r[7] or "",
                        "feishu_error": r[8] or "",
                    }
                    for r in raw
                ]
        for n in rows:
            n.setdefault("feishu_status", "")
            n.setdefault("feishu_error", "")
            if n["feishu_error"]:
                n["feishu_error"] = feishu_error_text(n["feishu_error"])
            n["feishu_label"] = {"sent": "已发送到飞书", "failed": "飞书发送失败"}.get(
                n["feishu_status"], ""
            )
        return rows

    def mark_notification_read(self, user_id: str, note_id: str) -> dict | None:
        user_id = (user_id or "").strip() or "admin"
        with self._lock:
            if self.path is None:
                for n in self._mem_notes:
                    if n["id"] == note_id and n["user_id"] == user_id:
                        n["read"] = True
                        out = dict(n)
                        if out.get("feishu_error"):
                            out["feishu_error"] = feishu_error_text(out["feishu_error"])
                        return out
                return None
            with self._session() as conn:
                hit = conn.execute(
                    "SELECT id, user_id, submission_id, created_at, title, body, read, "
                    "feishu_status, feishu_error "
                    "FROM notifications WHERE id=? AND user_id=?",
                    (note_id, user_id),
                ).fetchone()
                if not hit:
                    return None
                conn.execute("UPDATE notifications SET read=1 WHERE id=?", (note_id,))
            return {
                "id": hit[0],
                "user_id": hit[1],
                "submission_id": hit[2],
                "created_at": hit[3],
                "title": hit[4],
                "body": hit[5],
                "read": True,
                "feishu_status": hit[7] or "",
                "feishu_error": feishu_error_text(hit[8]) if hit[8] else "",
            }

    def create_submission(
        self,
        user_id: str,
        challenge_id: str,
        repo_url: str = "",
        pasted_source: str = "",
        how_to_run: str = "",
        known_issues: str = "",
        fetch_repo=None,
        review_fn=None,
    ) -> dict:
        user_id = (user_id or "").strip() or "admin"
        challenge = get_challenge(challenge_id)
        if not challenge:
            raise ChallengeError("没有这个 Challenge。")
        profile = self.get_profile(user_id)
        if not profile.get("name") or not profile.get("student_id"):
            raise ChallengeError("请先在个人中心填写姓名和学号。")
        repo_url = (repo_url or "").strip()
        pasted_source = (pasted_source or "").strip()
        how_to_run = (how_to_run or "").strip()
        known_issues = (known_issues or "").strip()
        if not repo_url and not pasted_source:
            raise ChallengeError("请提供 GitHub 公开仓库链接，或粘贴源码。")
        if len(pasted_source) > MAX_CHARS:
            raise ChallengeError(f"粘贴源码不要超过 {MAX_CHARS} 字。")

        fetch_repo = fetch_repo or fetch_public_repo
        review_fn = review_fn or (
            lambda ch, sub, info, scope: _call_model_review(ch, sub, info, scope)
        )

        repo_info = None
        if repo_url:
            try:
                repo_info = fetch_repo(repo_url)
            except ChallengeError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ChallengeError(f"读取公开仓库失败：{type(exc).__name__}") from exc
            if not (repo_info.get("files") or pasted_source):
                raise ChallengeError("公开仓库里没有读到源码、测试或 README，请检查仓库或改用粘贴源码。")

        sub_id = _new_id("sub")
        submission = {
            "id": sub_id,
            "user_id": user_id,
            "student_name": profile["name"],
            "student_no": profile["student_id"],
            "challenge_id": challenge["id"],
            "challenge_name": challenge["name"],
            "created_at": _now_label(),
            "status": "reviewing",
            "repo_url": repo_url,
            "pasted_source": pasted_source,
            "how_to_run": how_to_run,
            "known_issues": known_issues,
            "commit_sha": (repo_info or {}).get("commit_sha") or "",
            "default_branch": (repo_info or {}).get("default_branch") or "",
            "review": None,
        }
        self._save_raw(submission)

        scope = _build_scope(submission, repo_info)
        review = review_fn(challenge, submission, repo_info, scope)
        submission["review"] = review
        submission["status"] = "demo" if review.get("mode") == "demo" else "reviewed"
        self._save_raw(submission)
        note_id = self._notify(
            user_id,
            sub_id,
            title=f"Challenge 评审完成：{challenge['name']}",
            body="可以在提交记录或作品集里查看评分和改进建议。",
        )
        public = self._public_submission(submission, include_source=True)
        # 飞书发送失败不影响评审结果
        try:
            delivery = self._deliver_feishu(user_id, note_id, build_feishu_text(public))
        except Exception:  # noqa: BLE001
            delivery = {"status": "failed", "error": FEISHU_GENERIC_ERROR}
            self._set_note_feishu(note_id, "failed", delivery["error"])
        public["feishu"] = delivery
        public["notification_id"] = note_id
        return public

    # ---------- 飞书连接 ----------

    def _feishu_row(self, user_id: str) -> dict | None:
        if self.path is None:
            row = self._mem_feishu.get(user_id)
            return dict(row) if row else None
        with self._session() as conn:
            hit = conn.execute(
                "SELECT webhook, secret, status, last_error, updated_at "
                "FROM feishu_settings WHERE user_id=?",
                (user_id,),
            ).fetchone()
        if not hit:
            return None
        return {
            "webhook": hit[0],
            "secret": hit[1],
            "status": hit[2],
            "last_error": hit[3],
            "updated_at": hit[4],
        }

    def _feishu_write(self, user_id: str, row: dict | None) -> None:
        if self.path is None:
            if row is None:
                self._mem_feishu.pop(user_id, None)
            else:
                self._mem_feishu[user_id] = dict(row)
            return
        with self._session() as conn:
            if row is None:
                conn.execute("DELETE FROM feishu_settings WHERE user_id=?", (user_id,))
            else:
                conn.execute(
                    "INSERT INTO feishu_settings (user_id, webhook, secret, status, last_error, updated_at) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET webhook=excluded.webhook, "
                    "secret=excluded.secret, status=excluded.status, last_error=excluded.last_error, "
                    "updated_at=excluded.updated_at",
                    (
                        user_id,
                        row["webhook"],
                        row["secret"],
                        row["status"],
                        row["last_error"],
                        row["updated_at"],
                    ),
                )

    @staticmethod
    def _feishu_public(row: dict | None) -> dict:
        if not row or not row.get("webhook"):
            return {
                "connected": False,
                "status": "",
                "status_label": "未连接",
                "webhook_masked": "",
                "has_secret": False,
                "last_error": "",
            }
        status = row.get("status") or "connected"
        return {
            "connected": True,
            "status": status,
            "status_label": FEISHU_STATUS_LABELS.get(status, "已连接"),
            "webhook_masked": mask_feishu_webhook(row["webhook"]),
            "has_secret": bool(row.get("secret")),
            "last_error": feishu_error_text(row["last_error"]) if row.get("last_error") else "",
        }

    def get_feishu(self, user_id: str) -> dict:
        user_id = (user_id or "").strip() or "admin"
        with self._lock:
            return self._feishu_public(self._feishu_row(user_id))

    def save_feishu(self, user_id: str, webhook: str, secret: str | None = None) -> dict:
        user_id = (user_id or "").strip() or "admin"
        webhook = (webhook or "").strip()
        secret = None if secret is None else str(secret).strip()
        with self._lock:
            old = self._feishu_row(user_id)
            if webhook:
                clean = validate_feishu_webhook(webhook)
            elif old and old.get("webhook"):
                clean = old["webhook"]
            else:
                raise ChallengeError("请填写飞书机器人地址。")
            if secret:
                if len(secret) > 200:
                    raise ChallengeError("签名校验密钥太长。")
                new_secret = secret
            elif old and old.get("webhook") == clean:
                new_secret = old.get("secret") or ""
            else:
                new_secret = ""
            row = {
                "webhook": clean,
                "secret": new_secret,
                "status": "connected",
                "last_error": "",
                "updated_at": _now_label(),
            }
            self._feishu_write(user_id, row)
            return self._feishu_public(row)

    def clear_feishu_secret(self, user_id: str) -> dict:
        user_id = (user_id or "").strip() or "admin"
        with self._lock:
            old = self._feishu_row(user_id)
            if not old:
                raise ChallengeError("还没有连接飞书。")
            old["secret"] = ""
            old["updated_at"] = _now_label()
            self._feishu_write(user_id, old)
            return self._feishu_public(old)

    def disconnect_feishu(self, user_id: str) -> dict:
        user_id = (user_id or "").strip() or "admin"
        with self._lock:
            self._feishu_write(user_id, None)
            return self._feishu_public(None)

    def _send_feishu(self, user_id: str, text: str, sender=None) -> tuple[bool, str]:
        row = self._feishu_row(user_id)
        if not row or not row.get("webhook"):
            return False, "还没有连接飞书。"
        sender = sender or post_feishu
        try:
            ok, err = sender(row["webhook"], row.get("secret") or "", text)
        except Exception:  # noqa: BLE001
            ok, err = False, FEISHU_GENERIC_ERROR
        row["status"] = "connected" if ok else "failed"
        row["last_error"] = "" if ok else feishu_error_text(err)
        row["updated_at"] = _now_label()
        self._feishu_write(user_id, row)
        return ok, row["last_error"]

    def test_feishu(self, user_id: str, sender=None) -> dict:
        user_id = (user_id or "").strip() or "admin"
        with self._lock:
            row = self._feishu_row(user_id)
            if not row or not row.get("webhook"):
                raise ChallengeError("还没有连接飞书，请先保存飞书机器人地址。")
            ok, err = self._send_feishu(user_id, "办公助手飞书连接测试", sender)
            return {"sent": ok, "error": err, "feishu": self._feishu_public(self._feishu_row(user_id))}

    def _set_note_feishu(self, note_id: str, status: str, error: str) -> None:
        with self._lock:
            if self.path is None:
                for n in self._mem_notes:
                    if n["id"] == note_id:
                        n["feishu_status"] = status
                        n["feishu_error"] = error
                return
            with self._session() as conn:
                conn.execute(
                    "UPDATE notifications SET feishu_status=?, feishu_error=? WHERE id=?",
                    (status, error, note_id),
                )

    def _deliver_feishu(self, user_id: str, note_id: str, text: str, sender=None) -> dict:
        with self._lock:
            row = self._feishu_row(user_id)
            if not row or not row.get("webhook"):
                return {"status": "none", "error": ""}
            ok, err = self._send_feishu(user_id, text, sender)
        status = "sent" if ok else "failed"
        self._set_note_feishu(note_id, status, "" if ok else err)
        return {"status": status, "error": "" if ok else err}

    def retry_feishu(self, user_id: str, note_id: str, sender=None) -> dict | None:
        user_id = (user_id or "").strip() or "admin"
        with self._lock:
            note = None
            if self.path is None:
                for n in self._mem_notes:
                    if n["id"] == note_id and n["user_id"] == user_id:
                        note = dict(n)
            else:
                with self._session() as conn:
                    hit = conn.execute(
                        "SELECT submission_id FROM notifications WHERE id=? AND user_id=?",
                        (note_id, user_id),
                    ).fetchone()
                note = {"submission_id": hit[0]} if hit else None
            if not note:
                return None
            row = self._feishu_row(user_id)
            if not row or not row.get("webhook"):
                raise ChallengeError("还没有连接飞书，请先在通知页保存飞书机器人地址。")
            sub = None
            if self.path is None:
                sub = self._mem_subs.get(note["submission_id"])
            else:
                with self._session() as conn:
                    hit = conn.execute(
                        "SELECT payload FROM submissions WHERE id=?", (note["submission_id"],)
                    ).fetchone()
                sub = json.loads(hit[0]) if hit else None
            if not sub:
                raise ChallengeError("没有这条提交。")
            text = build_feishu_text(self._public_submission(sub, include_source=False))
        delivery = self._deliver_feishu(user_id, note_id, text, sender)
        return {"delivery": delivery, "feishu": self.get_feishu(user_id)}

    def _notify(self, user_id: str, submission_id: str, title: str, body: str) -> str:
        note = {
            "id": _new_id("note"),
            "user_id": user_id,
            "submission_id": submission_id,
            "created_at": _now_label(),
            "title": title,
            "body": body,
            "read": False,
            "feishu_status": "",
            "feishu_error": "",
        }
        with self._lock:
            if self.path is None:
                self._mem_notes.insert(0, note)
                self._mem_notes = self._mem_notes[:100]
                return note["id"]
            with self._session() as conn:
                conn.execute(
                    "INSERT INTO notifications "
                    "(id, user_id, submission_id, created_at, title, body, read) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        note["id"],
                        note["user_id"],
                        note["submission_id"],
                        note["created_at"],
                        note["title"],
                        note["body"],
                        0,
                    ),
                )
        return note["id"]

    def _save_raw(self, submission: dict) -> None:
        text = json.dumps(submission, ensure_ascii=False)
        with self._lock:
            if self.path is None:
                self._mem_subs[submission["id"]] = dict(submission)
                return
            with self._session() as conn:
                conn.execute(
                    "INSERT INTO submissions (id, user_id, challenge_id, created_at, status, payload) "
                    "VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET status=excluded.status, payload=excluded.payload",
                    (
                        submission["id"],
                        submission["user_id"],
                        submission["challenge_id"],
                        submission["created_at"],
                        submission["status"],
                        text,
                    ),
                )

    def _public_submission(self, row: dict, include_source: bool) -> dict:
        item = {
            "id": row.get("id"),
            "user_id": row.get("user_id"),
            "student_name": row.get("student_name"),
            "student_no": row.get("student_no"),
            "challenge_id": row.get("challenge_id"),
            "challenge_name": row.get("challenge_name"),
            "created_at": row.get("created_at"),
            "status": row.get("status"),
            "status_label": status_label(row.get("status") or ""),
            "repo_url": row.get("repo_url") or "",
            "how_to_run": row.get("how_to_run") or "",
            "known_issues": row.get("known_issues") or "",
            "commit_sha": row.get("commit_sha") or "",
            "default_branch": row.get("default_branch") or "",
            "review": row.get("review"),
            "has_pasted_source": bool((row.get("pasted_source") or "").strip()),
        }
        if include_source:
            item["pasted_source"] = row.get("pasted_source") or ""
        self._fix_old_scope(row, item)
        return item

    @staticmethod
    def _fix_old_scope(row: dict, item: dict) -> None:
        """早先保存的粘贴源码提交，评审范围字符数记成了 0，读出时补上。"""
        review = item.get("review")
        if not isinstance(review, dict):
            return
        scope = review.get("scope")
        if not isinstance(scope, dict):
            return
        pasted = (row.get("pasted_source") or "").strip()
        if not pasted or scope.get("pasted_chars_counted"):
            return
        scope = dict(scope)
        scope["pasted_chars"] = len(pasted)
        scope["chars_read"] = int(scope.get("chars_read") or 0) + len(pasted)
        scope["pasted_chars_counted"] = True
        review = dict(review)
        review["scope"] = scope
        item["review"] = review


def open_store(install: Path, store_path: Path | None = None) -> ChallengeStore:
    path = store_path
    if path is None:
        path = install / CHALLENGE_DB
    store = ChallengeStore(path=path)
    store.open()
    return store
