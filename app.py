"""办公助手的页面和接口。

模型调用在 agent_loop.py。本文件只收任务、转交循环、等用户确认写入，并提供下载。
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request, send_file

import tools
from agent_loop import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    MODELS,
    ConfigError,
    Task,
    normalize_base_url,
    resolve_key,
    resolve_model,
    run_task,
)

ROOT = Path(__file__).resolve().parent


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def create_app(workspace: str | Path | None = None) -> Flask:
    load_dotenv(ROOT / ".env")
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
    app.config["MAX_CONTENT_LENGTH"] = 1_000_000
    app.config["CONFIRM_TIMEOUT"] = float(os.environ.get("CONFIRM_TIMEOUT", "600"))
    app.config["MODEL_TIMEOUT"] = float(os.environ.get("MODEL_TIMEOUT", "90"))

    if workspace is None:
        configured = os.environ.get("WORKSPACE_DIR", str(ROOT / "workspace"))
        location = Path(configured)
        if not location.is_absolute():
            location = ROOT / location
    else:
        location = Path(workspace)
    location.mkdir(parents=True, exist_ok=True)
    app.config["WORKSPACE"] = location.resolve()
    app.config["TASKS"] = {}
    app.config["TASK_LOCK"] = threading.Lock()

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/favicon.ico")
    def favicon():
        return ("", 204)

    @app.get("/api/config")
    def config():
        model = os.environ.get("NEWAPI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
        if model not in MODELS:
            model = DEFAULT_MODEL
        base = os.environ.get("NEWAPI_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
        return jsonify(
            ok=True,
            base_url=base,
            model=model,
            models=list(MODELS),
            has_env_key=bool(os.environ.get("NEWAPI_API_KEY", "").strip()),
            workspace=str(app.config["WORKSPACE"]),
        )

    @app.get("/api/tasks")
    def list_tasks():
        with app.config["TASK_LOCK"]:
            tasks = list(app.config["TASKS"].values())
        return jsonify(ok=True, tasks=[task.summary() for task in reversed(tasks)])

    @app.post("/api/tasks")
    def create_task():
        data = request.get_json(silent=True) or {}
        text = str(data.get("task") or "").strip()
        if not text:
            return jsonify(ok=False, error="先写要做的事。", code="config"), 400
        if len(text) > 4000:
            return jsonify(ok=False, error="任务请控制在 4000 字以内。", code="config"), 400
        try:
            model = resolve_model(str(data.get("model") or ""))
            base_url = normalize_base_url(str(data.get("base_url") or ""))
            api_key = resolve_key(str(data.get("api_key") or ""), os.environ.get("NEWAPI_API_KEY", ""))
        except ConfigError as exc:
            return jsonify(ok=False, error=str(exc), code="config"), 400
        task = Task(
            text=text,
            model=model,
            base_url=base_url,
            api_key=api_key,
            workspace=app.config["WORKSPACE"],
            allowlist=os.environ.get("FETCH_ALLOWLIST", ""),
            model_timeout=app.config["MODEL_TIMEOUT"],
        )
        task.inflight = True
        with app.config["TASK_LOCK"]:
            app.config["TASKS"][task.id] = task
        _start(app, task)
        return jsonify(ok=True, task=task.to_public())

    @app.get("/api/tasks/<task_id>")
    def get_task(task_id: str):
        task = _task(app, task_id)
        if task is None:
            return jsonify(ok=False, error="没有这个任务。"), 404
        return jsonify(ok=True, task=task.to_public())

    @app.post("/api/tasks/<task_id>/confirm")
    def confirm(task_id: str):
        task = _task(app, task_id)
        if task is None:
            return jsonify(ok=False, error="没有这个任务。"), 404
        data = request.get_json(silent=True) or {}
        with task.lock:
            if task.status != "awaiting_confirmation" or task.pending is None or task.confirm_result is not None:
                return jsonify(ok=False, error="现在没有等待确认的写入。"), 409
            task.confirm_result = {
                "approved": bool(data.get("approved")),
                "also_docx": bool(data.get("also_docx")),
            }
            task.confirm_event.set()
        return jsonify(ok=True)

    @app.post("/api/tasks/<task_id>/followup")
    def followup(task_id: str):
        task = _task(app, task_id)
        if task is None:
            return jsonify(ok=False, error="没有这个任务。"), 404
        data = request.get_json(silent=True) or {}
        text = str(data.get("message") or "").strip()
        if not text:
            return jsonify(ok=False, error="先写追问。", code="config"), 400
        if len(text) > 2000:
            return jsonify(ok=False, error="追问请控制在 2000 字以内。", code="config"), 400
        try:
            next_model = resolve_model(str(data.get("model"))) if str(data.get("model") or "").strip() else None
            next_base = normalize_base_url(str(data.get("base_url"))) if str(data.get("base_url") or "").strip() else None
            next_key = (
                resolve_key(str(data.get("api_key")), os.environ.get("NEWAPI_API_KEY", ""))
                if str(data.get("api_key") or "").strip()
                else None
            )
        except ConfigError as exc:
            return jsonify(ok=False, error=str(exc), code="config"), 400
        with task.lock:
            alive = task.thread is not None and task.thread.is_alive()
            if task.inflight or task.writing or alive or task.status in {"running", "awaiting_confirmation"}:
                if task.status == "awaiting_confirmation":
                    message = "这条任务正在等你确认写入，追问没有开始。请先确认、先不写，或取消。"
                elif task.status == "cancelled":
                    message = "取消正在收尾，这一条追问没有开始。请等一下再发。"
                else:
                    message = "这条任务正在处理上一条，追问没有开始。请等它结束，或先取消。"
                return jsonify(ok=False, error=message), 409
            task.inflight = True
            task.cancel_requested = False
            task.writing = False
            task.status = "running"
            task.phase = "planning"
            task.error = None
            task.pending = None
            task.confirm_result = None
            task.confirm_event.clear()
            if next_model:
                task.model = next_model
            if next_base:
                task.base_url = next_base
            if next_key:
                task.api_key = next_key
        task.add_user(text)
        _start(app, task)
        return jsonify(ok=True, task=task.to_public())

    @app.post("/api/tasks/<task_id>/cancel")
    def cancel(task_id: str):
        task = _task(app, task_id)
        if task is None:
            return jsonify(ok=False, error="没有这个任务。"), 404
        with task.lock:
            if task.writing:
                return jsonify(ok=False, error="文件正在写入，这一下取消不了。"), 409
            if task.status not in {"running", "awaiting_confirmation"}:
                return jsonify(ok=False, error="这条任务没有在进行，不用取消。"), 409
            task.cancel_requested = True
            if task.status == "awaiting_confirmation":
                task.confirm_result = {"approved": False, "cancelled": True, "also_docx": False}
                task.confirm_event.set()
            task.status = "cancelled"
            task.pending = None
        task.add_event("note", summary="已取消。未确认的内容不会写入。")
        return jsonify(ok=True, task=task.to_public())

    @app.get("/api/tasks/<task_id>/download/<path:rel>")
    def download(task_id: str, rel: str):
        task = _task(app, task_id)
        if task is None:
            abort(404)
        try:
            target = tools.resolve(task.workspace, rel)
            rel_norm = tools.relative(task.workspace, target)
        except tools.ToolError:
            abort(404)
        with task.lock:
            allowed = rel_norm in task.deliverables
        if not allowed or not target.is_file():
            abort(404)
        return send_file(target, as_attachment=True, download_name=target.name)

    return app


def _task(app: Flask, task_id: str) -> Task | None:
    with app.config["TASK_LOCK"]:
        return app.config["TASKS"].get(task_id)


def _start(app: Flask, task: Task) -> None:
    timeout = float(app.config["CONFIRM_TIMEOUT"])

    def worker() -> None:
        run_task(task, confirm_timeout=timeout)

    task.thread = threading.Thread(target=worker, name=f"task-{task.id[:8]}", daemon=True)
    task.thread.start()


app = create_app()


def main() -> None:
    port = int(os.environ.get("PORT", "4721"))
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"办公助手 http://{host}:{port}/")
    print("关掉这个窗口就停。New API 如果已经在跑，不会被关掉。")
    app.run(host=host, port=port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
