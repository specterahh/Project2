"""办公助手的页面和接口。

模型调用在 agent_loop.py。本文件只收任务、转交循环、等用户确认写入，并提供下载。
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request, send_file

import launcher
import tools
import workspace_config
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


def create_app(workspace: str | Path | None = None, settings_path: str | Path | None = None) -> Flask:
    install = workspace_config.install_dir()
    bundled = workspace_config.bundle_dir()
    load_dotenv(install / ".env")
    app = Flask(
        __name__,
        template_folder=str(bundled / "templates"),
        static_folder=str(bundled / "static"),
    )
    app.json.ensure_ascii = False
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
    app.config["MAX_CONTENT_LENGTH"] = 1_000_000
    app.config["CONFIRM_TIMEOUT"] = float(os.environ.get("CONFIRM_TIMEOUT", "600"))
    app.config["MODEL_TIMEOUT"] = float(os.environ.get("MODEL_TIMEOUT", "90"))

    warning = ""
    if workspace is not None:
        location = Path(workspace).expanduser()
        if not location.is_absolute():
            location = install / location
        location = location.resolve(strict=False)
        location.mkdir(parents=True, exist_ok=True)
        default = location
        persist = Path(settings_path) if settings_path is not None else None
    else:
        default = workspace_config.default_workspace(install)
        default.mkdir(parents=True, exist_ok=True)
        persist = Path(settings_path) if settings_path is not None else install / workspace_config.SETTINGS_NAME
        location = default
        saved, load_error = workspace_config.read_setting(persist)
        if load_error:
            warning = load_error
        elif saved:
            try:
                parsed = workspace_config.parse_workspace_path(saved, install)
                location = workspace_config.prepare_workspace(parsed, install)
            except workspace_config.WorkspaceError as exc:
                warning = f"上次保存的工作区现在用不了：{exc} 已改用默认文件夹。"
                location = default
        if location == default:
            workspace_config.seed_example(location, bundled)

    state = workspace_config.WorkspaceState(location)
    app.config["WORKSPACE_STATE"] = state
    app.config["WORKSPACE"] = location
    app.config["WORKSPACE_DEFAULT"] = default
    app.config["WORKSPACE_WARNING"] = warning
    app.config["WORKSPACE_SETTINGS"] = persist
    app.config["INSTALL_DIR"] = install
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
            **_workspace_public(app),
        )

    @app.get("/api/workspace")
    def get_workspace():
        return jsonify(ok=True, **_workspace_public(app))

    @app.post("/api/workspace")
    def set_workspace():
        data = request.get_json(silent=True) or {}
        install = app.config["INSTALL_DIR"]
        default = app.config["WORKSPACE_DEFAULT"]
        settings = app.config["WORKSPACE_SETTINGS"]
        reset = bool(data.get("reset"))
        if not reset:
            try:
                target = workspace_config.parse_workspace_path(str(data.get("path") or ""), install)
            except workspace_config.WorkspaceError as exc:
                return jsonify(ok=False, error=str(exc)), 400
        if _workspace_busy(app):
            return jsonify(
                ok=False,
                error="有任务正在处理或等待确认写入，工作区没有改。请等它结束，或先取消。",
            ), 409
        if reset:
            try:
                default.mkdir(parents=True, exist_ok=True)
                workspace_config.clear_setting(settings)
                workspace_config.seed_example(default, workspace_config.bundle_dir())
            except (workspace_config.WorkspaceError, OSError) as exc:
                return jsonify(ok=False, error=str(exc)), 400
            target = default
        else:
            try:
                target = workspace_config.prepare_workspace(target, install)
            except workspace_config.WorkspaceError as exc:
                return jsonify(ok=False, error=str(exc)), 400
            if settings is not None:
                try:
                    workspace_config.write_setting(settings, target)
                except OSError as exc:
                    return jsonify(ok=False, error=f"路径检查过了，但没有保存成功：{exc}"), 500
        app.config["WORKSPACE_STATE"].set(target)
        app.config["WORKSPACE"] = target
        app.config["WORKSPACE_WARNING"] = ""
        return jsonify(ok=True, **_workspace_public(app))

    @app.post("/api/workspace/browse")
    def browse_workspace():
        initial = str(app.config["WORKSPACE_STATE"].get())
        try:
            chosen = launcher.pick_folder(initial)
        except launcher.FolderDialogError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        if not chosen:
            return jsonify(ok=True, cancelled=True, path="")
        return jsonify(ok=True, cancelled=False, path=chosen)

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
            workspace=app.config["WORKSPACE_STATE"],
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
        with task.lock:
            allowed = set(task.deliverables)
            roots = {key: Path(value) for key, value in task.deliverable_roots.items()}
            fallback = task.workspace
        key = (rel or "").strip().replace("\\", "/")
        root = roots.get(key, fallback)
        try:
            target = tools.resolve(root, rel)
            rel_norm = tools.relative(root, target)
        except tools.ToolError:
            abort(404)
        if rel_norm not in allowed:
            abort(404)
        rooted = roots.get(rel_norm, root)
        if rooted != root:
            try:
                target = tools.resolve(rooted, rel_norm)
            except tools.ToolError:
                abort(404)
        if not target.is_file():
            abort(404)
        return send_file(target, as_attachment=True, download_name=target.name)

    return app


def _workspace_public(app: Flask) -> dict:
    current = app.config["WORKSPACE_STATE"].get()
    default = app.config["WORKSPACE_DEFAULT"]
    return {
        "workspace": str(current),
        "workspace_default": str(default),
        "workspace_is_default": current == default,
        "workspace_warning": app.config.get("WORKSPACE_WARNING") or "",
    }


def _workspace_busy(app: Flask) -> bool:
    with app.config["TASK_LOCK"]:
        tasks = list(app.config["TASKS"].values())
    for task in tasks:
        with task.lock:
            alive = task.thread is not None and task.thread.is_alive()
            if task.inflight or task.writing or alive or task.status in {"running", "awaiting_confirmation"}:
                return True
    return False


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
    frozen = bool(getattr(sys, "frozen", False))
    if frozen and not launcher.startup_for_exe():
        return
    port = int(os.environ.get("PORT", "4721"))
    host = os.environ.get("HOST", "127.0.0.1")
    if not frozen:
        print(f"办公助手 http://{host}:{port}/")
        print("关掉这个窗口就停。New API 如果已经在跑，不会被关掉。")
    try:
        app.run(host=host, port=port, threaded=True, use_reloader=False)
    except OSError as exc:
        print(f"页面没有启动：{exc}")
        if frozen:
            launcher.pause()


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    main()
