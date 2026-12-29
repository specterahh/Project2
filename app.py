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
import models_config
import task_store
import tools
import workspace_config
import platform_hub
import knowledge_base
import meeting_workflow
import challenge_lab
from agent_loop import (
    DEFAULT_BASE_URL,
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


def create_app(
    workspace: str | Path | None = None,
    settings_path: str | Path | None = None,
    store_path: str | Path | None = None,
    models_path: str | Path | None = None,
) -> Flask:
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
    app.config["MAX_CONTENT_LENGTH"] = 8_000_000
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

    book = None
    if not warning:
        book, book_warning = workspace_config.load_book(persist, location, default, install)
        if book_warning:
            warning = book_warning
    if book is None:
        book = workspace_config.WorkspaceBook.single(
            location,
            "默认" if location == default else (location.name or "工作区"),
        )
    if book.active_path() != location:
        book.activate_folder(location, "默认" if location == default else None)
    state = workspace_config.WorkspaceState(location)
    app.config["WORKSPACE_BOOK"] = book
    app.config["WORKSPACE_STATE"] = state
    app.config["WORKSPACE"] = state.get()
    app.config["WORKSPACE_DEFAULT"] = default
    app.config["WORKSPACE_WARNING"] = warning
    app.config["WORKSPACE_SETTINGS"] = persist
    app.config["INSTALL_DIR"] = install
    app.config["TASK_LOCK"] = threading.Lock()
    history = _open_history(install, workspace, settings_path, store_path)
    app.config["TASK_STORE"] = history
    app.config["TASKS"] = _load_tasks(history, state)
    app.config["HISTORY_ERROR"] = history.error
    preferred = os.environ.get("NEWAPI_MODEL", "").strip()
    app.config["MODELS"] = models_config.ModelBook(
        _models_path(install, workspace, settings_path, models_path),
        preferred,
    )

    hub_path = None
    if store_path is not None:
        hub_path = Path(store_path).with_name(platform_hub.PLATFORM_DB)
    elif settings_path is not None:
        hub_path = Path(settings_path).with_name(platform_hub.PLATFORM_DB)
    elif workspace is None:
        hub_path = install / platform_hub.PLATFORM_DB
    hub = platform_hub.PlatformHub(path=hub_path)
    hub.open()
    app.config["PLATFORM"] = hub

    kb_path = None
    if store_path is not None:
        kb_path = Path(store_path).with_name(knowledge_base.KB_DB)
    elif settings_path is not None:
        kb_path = Path(settings_path).with_name(knowledge_base.KB_DB)
    elif workspace is None:
        kb_path = install / knowledge_base.KB_DB
    kb = knowledge_base.KnowledgeBase(
        path=kb_path,
        files_dir=(kb_path.parent / knowledge_base.KB_FILES) if kb_path is not None else None,
    )
    kb.open()
    app.config["KNOWLEDGE"] = kb
    wf_path = None
    if store_path is not None:
        wf_path = Path(store_path).with_name(meeting_workflow.WF_DB)
    elif settings_path is not None:
        wf_path = Path(settings_path).with_name(meeting_workflow.WF_DB)
    elif workspace is None:
        wf_path = install / meeting_workflow.WF_DB
    workflows = meeting_workflow.WorkflowStore(path=wf_path)
    workflows.open()
    app.config["WORKFLOWS"] = workflows
    ch_path = None
    if store_path is not None:
        ch_path = Path(store_path).with_name(challenge_lab.CHALLENGE_DB)
    elif settings_path is not None:
        ch_path = Path(settings_path).with_name(challenge_lab.CHALLENGE_DB)
    elif workspace is None:
        ch_path = install / challenge_lab.CHALLENGE_DB
    challenge_store = challenge_lab.ChallengeStore(path=ch_path)
    challenge_store.open()
    app.config["CHALLENGE"] = challenge_store
    for loaded in app.config["TASKS"].values():
        loaded.platform = hub
        loaded.knowledge = kb

    def _due_job(item):
        # 本机 .env 里有密钥时，到点或点「立即执行」就按这条定时任务真正开跑。
        # 密钥只从环境变量读，不写进定时任务记录，也不进仓库。
        prompt = str(item.get("prompt") or "").strip()
        if not prompt:
            return {"status": "没有要做的事", "task_created": False, "prompt": ""}
        try:
            api_key = resolve_key("", os.environ.get("NEWAPI_API_KEY", ""))
        except ConfigError:
            return {
                "status": "已登记触发，本机还没有可用密钥",
                "task_created": False,
                "prompt": prompt,
            }
        if _workspace_busy(app):
            return {"status": "工作区正忙，这次没有开始", "task_created": False, "prompt": prompt}
        try:
            model = _resolve_requested_model(app, "")
            base_url = normalize_base_url(os.environ.get("NEWAPI_BASE_URL", "") or DEFAULT_BASE_URL)
        except ConfigError as exc:
            return {"status": f"失败：{exc}", "task_created": False, "prompt": prompt}
        book = app.config["WORKSPACE_BOOK"]
        agent_id = str(item.get("agent_id") or "executor").strip() or "executor"
        task = Task(
            text=prompt,
            model=model,
            base_url=base_url,
            api_key=api_key,
            workspace=app.config["WORKSPACE_STATE"],
            allowlist=os.environ.get("FETCH_ALLOWLIST", ""),
            model_timeout=app.config["MODEL_TIMEOUT"],
            temperature=app.config["MODELS"].temperature_of(model),
            workspace_name=book.active_name(),
            on_change=app.config["TASK_STORE"].save_task,
        )
        task.agent_id = agent_id
        task.platform = hub
        task.knowledge = app.config["KNOWLEDGE"]
        task.inflight = True
        with app.config["TASK_LOCK"]:
            app.config["TASKS"][task.id] = task
        hub.audit("task.create", f"定时任务 {item.get('name') or ''} / {task.title} / agent={agent_id}")
        _start(app, task)
        return {
            "status": "已开始执行",
            "task_created": True,
            "task_id": task.id,
            "prompt": prompt,
        }

    hub.set_job_handler(_due_job)
    hub.start_scheduler()

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/favicon.ico")
    def favicon():
        return ("", 204)

    @app.get("/api/config")
    def config():
        base = os.environ.get("NEWAPI_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
        hub = app.config["PLATFORM"]
        return jsonify(
            ok=True,
            base_url=base,
            has_env_key=bool(os.environ.get("NEWAPI_API_KEY", "").strip()),
            history_error=app.config.get("HISTORY_ERROR") or "",
            platform_user=hub._user_public(hub.current_user_id),
            **app.config["MODELS"].public(),
            **_workspace_public(app),
        )

    @app.get("/api/models")
    def get_models():
        return jsonify(ok=True, note=_model_note(app), **app.config["MODELS"].public())

    @app.post("/api/models")
    def add_model():
        data = request.get_json(silent=True) or {}
        try:
            app.config["MODELS"].add(str(data.get("name") or ""), data.get("temperature"))
        except models_config.ModelError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        return jsonify(ok=True, note="已添加。", **app.config["MODELS"].public())

    @app.post("/api/models/active")
    def activate_model():
        data = request.get_json(silent=True) or {}
        try:
            app.config["MODELS"].set_active(str(data.get("name") or ""))
        except models_config.ModelError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        note = _model_note(app) or "已改用。"
        return jsonify(ok=True, note=note, **app.config["MODELS"].public())

    @app.post("/api/models/remove")
    def remove_model():
        data = request.get_json(silent=True) or {}
        try:
            app.config["MODELS"].remove(str(data.get("name") or ""))
        except models_config.ModelError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        return jsonify(ok=True, **app.config["MODELS"].public())

    @app.post("/api/models/temperature")
    def set_model_temperature():
        data = request.get_json(silent=True) or {}
        try:
            app.config["MODELS"].set_temperature(str(data.get("name") or ""), data.get("temperature"))
        except models_config.ModelError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        return jsonify(ok=True, **app.config["MODELS"].public())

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
            return _workspace_busy_response()
        book = app.config["WORKSPACE_BOOK"]
        snap = book.snapshot()
        if reset:
            try:
                default.mkdir(parents=True, exist_ok=True)
                workspace_config.clear_setting(settings)
                workspace_config.seed_example(default, workspace_config.bundle_dir())
            except (workspace_config.WorkspaceError, OSError) as exc:
                return jsonify(ok=False, error=str(exc)), 400
            book.reset_default(default)
            target = default
        else:
            try:
                target = workspace_config.prepare_workspace(target, install)
            except workspace_config.WorkspaceError as exc:
                return jsonify(ok=False, error=str(exc)), 400
            book.activate_folder(target, "默认" if target == default else None)
            if settings is not None:
                try:
                    workspace_config.write_book(settings, book)
                except OSError as exc:
                    book.restore(*snap)
                    return jsonify(ok=False, error=f"路径检查过了，但没有保存成功：{exc}"), 500
        app.config["WORKSPACE_STATE"].set(target)
        app.config["WORKSPACE"] = target
        app.config["WORKSPACE_WARNING"] = ""
        return jsonify(ok=True, **_workspace_public(app))

    @app.post("/api/workspaces")
    def change_workspaces():
        data = request.get_json(silent=True) or {}
        action = str(data.get("action") or "").strip()
        if _workspace_busy(app):
            return _workspace_busy_response()
        install = app.config["INSTALL_DIR"]
        book = app.config["WORKSPACE_BOOK"]
        snap = book.snapshot()
        try:
            if action == "add":
                folder = workspace_config.prepare_workspace(
                    workspace_config.parse_workspace_path(str(data.get("path") or ""), install),
                    install,
                )
                book.add(folder, str(data.get("name") or ""))
                target = folder
            elif action == "switch":
                target = workspace_config.prepare_workspace(book.switch(str(data.get("id") or "")), install)
            elif action == "remove":
                book.remove(str(data.get("id") or ""))
                target = workspace_config.prepare_workspace(book.active_path(), install)
            elif action == "rename":
                book.rename(str(data.get("id") or ""), str(data.get("name") or ""))
                target = book.active_path()
            else:
                return jsonify(ok=False, error="没有这个操作。"), 400
        except workspace_config.WorkspaceError as exc:
            book.restore(*snap)
            return jsonify(ok=False, error=str(exc)), 400
        if not _persist_book(app, book, snap):
            return jsonify(ok=False, error="工作区列表没有保存成功。路径没有改。"), 500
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
        return jsonify(
            ok=True,
            tasks=[task.summary() for task in reversed(tasks)],
            history_error=app.config.get("HISTORY_ERROR") or "",
        )

    @app.post("/api/tasks")
    def create_task():
        hub = app.config["PLATFORM"]
        if not hub.can("run_task"):
            return jsonify(ok=False, error="当前用户不能发起任务。", code="forbidden"), 403
        data = request.get_json(silent=True) or {}
        text = str(data.get("task") or "").strip()
        if not text:
            return jsonify(ok=False, error="先写要做的事。", code="config"), 400
        if len(text) > 4000:
            return jsonify(ok=False, error="任务请控制在 4000 字以内。", code="config"), 400
        try:
            model = _resolve_requested_model(app, str(data.get("model") or ""))
            base_url = normalize_base_url(str(data.get("base_url") or ""))
            api_key = resolve_key(str(data.get("api_key") or ""), os.environ.get("NEWAPI_API_KEY", ""))
        except ConfigError as exc:
            return jsonify(ok=False, error=str(exc), code="config"), 400
        book = app.config["WORKSPACE_BOOK"]
        agent_id = str(data.get("agent_id") or "executor").strip() or "executor"
        task = Task(
            text=text,
            model=model,
            base_url=base_url,
            api_key=api_key,
            workspace=app.config["WORKSPACE_STATE"],
            allowlist=os.environ.get("FETCH_ALLOWLIST", ""),
            model_timeout=app.config["MODEL_TIMEOUT"],
            temperature=app.config["MODELS"].temperature_of(model),
            workspace_name=book.active_name(),
            on_change=app.config["TASK_STORE"].save_task,
        )
        task.agent_id = agent_id
        task.platform = hub
        task.knowledge = app.config["KNOWLEDGE"]
        task.inflight = True
        with app.config["TASK_LOCK"]:
            app.config["TASKS"][task.id] = task
        hub.audit("task.create", f"{task.title} / agent={agent_id}")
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
        hub = app.config["PLATFORM"]
        if not hub.can("confirm_write"):
            return jsonify(ok=False, error="当前用户不能确认写入。", code="forbidden"), 403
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
        hub = app.config["PLATFORM"]
        if not hub.can("run_task"):
            return jsonify(ok=False, error="当前用户不能追问。", code="forbidden"), 403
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
            next_model = (
                _resolve_requested_model(app, str(data.get("model") or ""))
                if str(data.get("model") or "").strip()
                else None
            )
            next_base = normalize_base_url(str(data.get("base_url"))) if str(data.get("base_url") or "").strip() else None
            if str(data.get("api_key") or "").strip():
                next_key = resolve_key(str(data.get("api_key")), os.environ.get("NEWAPI_API_KEY", ""))
            elif task.api_key:
                next_key = None
            else:
                next_key = resolve_key("", os.environ.get("NEWAPI_API_KEY", ""))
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
                task.temperature = app.config["MODELS"].temperature_of(next_model)
            if next_base:
                task.base_url = next_base
            if next_key:
                task.api_key = next_key
            task.model_timeout = app.config["MODEL_TIMEOUT"]
            task.workspace_name = app.config["WORKSPACE_BOOK"].active_name()
            try:
                task.workspace_path = str(task.workspace)
            except Exception:
                pass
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



    @app.get("/api/platform")
    def platform_home():
        hub = app.config["PLATFORM"]
        with app.config["TASK_LOCK"]:
            tasks = list(app.config["TASKS"].values())
        data = hub.public()
        data["monitor"] = hub.monitor_with_tasks(tasks)
        data["store_stats"] = {
            "event_write_count": getattr(app.config["TASK_STORE"], "event_write_count", 0),
            "event_delete_all_count": getattr(app.config["TASK_STORE"], "event_delete_all_count", 0),
        }
        return jsonify(data)

    @app.post("/api/platform/agents/toggle")
    def platform_agent_toggle():
        hub = app.config["PLATFORM"]
        data = request.get_json(silent=True) or {}
        try:
            agent = hub.set_agent_enabled(str(data.get("id") or ""), bool(data.get("enabled")))
        except platform_hub.PlatformError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        payload = hub.public()
        payload["agent"] = agent
        return jsonify(payload)

    @app.post("/api/platform/agents/handoff")
    def platform_agent_handoff():
        hub = app.config["PLATFORM"]
        data = request.get_json(silent=True) or {}
        try:
            item = hub.handoff(
                str(data.get("task_id") or ""),
                str(data.get("from_agent") or ""),
                str(data.get("to_agent") or ""),
                str(data.get("reason") or ""),
            )
        except platform_hub.PlatformError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        task = _task(app, str(data.get("task_id") or ""))
        if task is not None:
            task.agent_id = item["to_agent"]
            task.add_event(
                "handoff",
                summary=f"{item['from_name']} → {item['to_name']}：{item['reason']}",
                from_agent=item["from_agent"],
                to_agent=item["to_agent"],
            )
        payload = hub.public()
        payload["handoff"] = item
        return jsonify(payload)

    @app.post("/api/platform/skills/toggle")
    def platform_skill_toggle():
        hub = app.config["PLATFORM"]
        data = request.get_json(silent=True) or {}
        try:
            skill = hub.set_skill_enabled(str(data.get("id") or ""), bool(data.get("enabled")))
        except platform_hub.PlatformError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        payload = hub.public()
        payload["skill"] = skill
        return jsonify(payload)

    @app.post("/api/platform/mcp/toggle")
    def platform_mcp_toggle():
        hub = app.config["PLATFORM"]
        data = request.get_json(silent=True) or {}
        try:
            server = hub.set_mcp_enabled(str(data.get("id") or ""), bool(data.get("enabled")))
        except platform_hub.PlatformError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        payload = hub.public()
        payload["server"] = server
        return jsonify(payload)

    @app.post("/api/platform/mcp/add")
    def platform_mcp_add():
        hub = app.config["PLATFORM"]
        data = request.get_json(silent=True) or {}
        try:
            server = hub.add_mcp_server(
                str(data.get("name") or ""),
                str(data.get("endpoint") or ""),
                str(data.get("transport") or "sse"),
            )
        except platform_hub.PlatformError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        payload = hub.public()
        payload["server"] = server
        return jsonify(payload)

    @app.post("/api/platform/mcp/call")
    def platform_mcp_call():
        hub = app.config["PLATFORM"]
        data = request.get_json(silent=True) or {}
        try:
            result = hub.call_mcp_tool(
                str(data.get("server_id") or ""),
                str(data.get("tool") or ""),
                data.get("arguments") if isinstance(data.get("arguments"), dict) else {},
            )
        except platform_hub.PlatformError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        payload = hub.public()
        payload["call"] = result
        return jsonify(payload)

    @app.post("/api/platform/schedules")
    def platform_schedule_add():
        hub = app.config["PLATFORM"]
        data = request.get_json(silent=True) or {}
        try:
            item = hub.add_schedule(
                str(data.get("name") or ""),
                str(data.get("prompt") or ""),
                data.get("every_minutes") or 60,
                str(data.get("agent_id") or "executor"),
            )
        except platform_hub.PlatformError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        payload = hub.public()
        payload["schedule"] = item
        return jsonify(payload)

    @app.post("/api/platform/schedules/toggle")
    def platform_schedule_toggle():
        hub = app.config["PLATFORM"]
        data = request.get_json(silent=True) or {}
        try:
            item = hub.set_schedule_enabled(str(data.get("id") or ""), bool(data.get("enabled")))
        except platform_hub.PlatformError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        payload = hub.public()
        payload["schedule"] = item
        return jsonify(payload)

    @app.post("/api/platform/schedules/run")
    def platform_schedule_run():
        hub = app.config["PLATFORM"]
        data = request.get_json(silent=True) or {}
        try:
            result = hub.run_schedule_now(str(data.get("id") or ""))
        except platform_hub.PlatformError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        payload = hub.public()
        payload["result"] = result
        return jsonify(payload)

    @app.post("/api/platform/users/switch")
    def platform_user_switch():
        hub = app.config["PLATFORM"]
        data = request.get_json(silent=True) or {}
        try:
            user = hub.switch_user(str(data.get("id") or ""))
        except platform_hub.PlatformError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        payload = hub.public()
        payload["current_user"] = user
        return jsonify(payload)




    @app.get("/api/knowledge")
    def knowledge_home():
        kb = app.config["KNOWLEDGE"]
        try:
            kb.sync_workspace_docs(app.config["WORKSPACE_STATE"].get())
        except Exception:
            pass
        data = kb.public()
        return jsonify(data)

    @app.post("/api/knowledge/upload")
    def knowledge_upload():
        hub = app.config["PLATFORM"]
        if not hub.can("run_task"):
            return jsonify(ok=False, error="当前用户不能加入知识库。", code="forbidden"), 403
        kb = app.config["KNOWLEDGE"]
        uploaded = request.files.get("file")
        if uploaded is None or not uploaded.filename:
            return jsonify(ok=False, error="先选择要加入的文档。"), 400
        data = uploaded.read()
        name = str(request.form.get("name") or "").strip()
        try:
            doc = kb.add_bytes(uploaded.filename, data, display_name=name)
            hub.audit("knowledge.add", f"{doc['name']} / {doc['filename']}")
        except knowledge_base.KnowledgeError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        payload = kb.public()
        payload["document"] = doc
        return jsonify(payload)

    @app.post("/api/knowledge/from_workspace")
    def knowledge_from_workspace():
        hub = app.config["PLATFORM"]
        if not hub.can("run_task"):
            return jsonify(ok=False, error="当前用户不能加入知识库。", code="forbidden"), 403
        kb = app.config["KNOWLEDGE"]
        body = request.get_json(silent=True) or {}
        rel = str(body.get("path") or "").strip()
        name = str(body.get("name") or "").strip()
        try:
            doc = kb.add_from_workspace(app.config["WORKSPACE_STATE"].get(), rel, display_name=name)
            hub.audit("knowledge.add_workspace", f"{doc['name']} / {doc['workspace_rel']}")
        except knowledge_base.KnowledgeError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        payload = kb.public()
        payload["document"] = doc
        return jsonify(payload)

    @app.post("/api/knowledge/replace")
    def knowledge_replace():
        hub = app.config["PLATFORM"]
        if not hub.can("run_task"):
            return jsonify(ok=False, error="当前用户不能更新知识库。", code="forbidden"), 403
        kb = app.config["KNOWLEDGE"]
        doc_id = str(request.form.get("id") or "").strip()
        uploaded = request.files.get("file")
        if not doc_id:
            return jsonify(ok=False, error="缺少文档 id。"), 400
        if uploaded is None or not uploaded.filename:
            return jsonify(ok=False, error="先选择用来替换的文档。"), 400
        try:
            doc = kb.replace_bytes(doc_id, uploaded.read(), filename=uploaded.filename)
            # if it was workspace-sourced, keep source as upload after explicit replace
            hub.audit("knowledge.replace", f"{doc['name']} / {doc['filename']}")
        except knowledge_base.KnowledgeError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        payload = kb.public()
        payload["document"] = doc
        return jsonify(payload)

    @app.post("/api/knowledge/delete")
    def knowledge_delete():
        hub = app.config["PLATFORM"]
        if not hub.can("run_task"):
            return jsonify(ok=False, error="当前用户不能删除知识库文档。", code="forbidden"), 403
        kb = app.config["KNOWLEDGE"]
        body = request.get_json(silent=True) or {}
        doc_id = str(body.get("id") or "").strip()
        try:
            doc = kb.get(doc_id)
            kb.delete(doc_id)
            hub.audit("knowledge.delete", (doc or {}).get("name") or doc_id)
        except knowledge_base.KnowledgeError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        return jsonify(kb.public())

    @app.post("/api/knowledge/sync")
    def knowledge_sync():
        kb = app.config["KNOWLEDGE"]
        changed = kb.sync_workspace_docs(app.config["WORKSPACE_STATE"].get())
        payload = kb.public()
        payload["changed"] = changed
        return jsonify(payload)

    @app.post("/api/knowledge/search")
    def knowledge_search():
        kb = app.config["KNOWLEDGE"]
        try:
            kb.sync_workspace_docs(app.config["WORKSPACE_STATE"].get())
        except Exception:
            pass
        body = request.get_json(silent=True) or {}
        query = str(body.get("query") or "").strip()
        try:
            hits = kb.search(query)
        except knowledge_base.KnowledgeError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        return jsonify(
            ok=True,
            hits=hits,
            message=kb.format_search_result(hits),
        )


    
    @app.get("/api/challenge/meta")
    def challenge_meta():
        return jsonify(
            ok=True,
            challenges=challenge_lab.list_challenges(),
            dimensions=challenge_lab.score_dimensions(),
            limits={
                "max_files": challenge_lab.MAX_FILES,
                "max_chars": challenge_lab.MAX_CHARS,
            },
            model_available=challenge_lab.model_available(),
        )

    @app.get("/api/challenge/profile")
    def challenge_profile_get():
        hub = app.config["PLATFORM"]
        store = app.config["CHALLENGE"]
        return jsonify(ok=True, profile=store.get_profile(hub.current_user_id))

    @app.post("/api/challenge/profile")
    def challenge_profile_save():
        hub = app.config["PLATFORM"]
        store = app.config["CHALLENGE"]
        data = request.get_json(silent=True) or {}
        try:
            profile = store.save_profile(
                hub.current_user_id,
                str(data.get("name") or ""),
                str(data.get("student_id") or ""),
            )
        except challenge_lab.ChallengeError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        hub.audit("challenge.profile", f"{profile['name']} / {profile['student_id']}")
        return jsonify(ok=True, profile=profile)

    @app.get("/api/challenge/challenges/<challenge_id>")
    def challenge_detail(challenge_id: str):
        item = challenge_lab.get_challenge(challenge_id)
        if not item:
            return jsonify(ok=False, error="没有这个 Challenge。"), 404
        return jsonify(ok=True, challenge=item, dimensions=challenge_lab.score_dimensions())

    @app.post("/api/challenge/submit")
    def challenge_submit():
        hub = app.config["PLATFORM"]
        if not hub.can("run_task"):
            return jsonify(ok=False, error="当前用户不能提交 Challenge。", code="forbidden"), 403
        store = app.config["CHALLENGE"]
        data = request.get_json(silent=True) or {}
        try:
            submission = store.create_submission(
                user_id=hub.current_user_id,
                challenge_id=str(data.get("challenge_id") or ""),
                repo_url=str(data.get("repo_url") or ""),
                pasted_source=str(data.get("pasted_source") or ""),
                how_to_run=str(data.get("how_to_run") or ""),
                known_issues=str(data.get("known_issues") or ""),
            )
        except challenge_lab.ChallengeError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        hub.audit(
            "challenge.submit",
            f"{submission.get('challenge_name')} / {submission.get('id')}",
        )
        return jsonify(ok=True, submission=submission)

    @app.get("/api/challenge/submissions")
    def challenge_submissions():
        hub = app.config["PLATFORM"]
        store = app.config["CHALLENGE"]
        return jsonify(ok=True, submissions=store.list_submissions(hub.current_user_id))

    @app.get("/api/challenge/submissions/<submission_id>")
    def challenge_submission_detail(submission_id: str):
        hub = app.config["PLATFORM"]
        store = app.config["CHALLENGE"]
        item = store.get_submission(hub.current_user_id, submission_id)
        if not item:
            return jsonify(ok=False, error="没有这条提交，或不属于当前用户。"), 404
        return jsonify(ok=True, submission=item)

    @app.get("/api/challenge/portfolio")
    def challenge_portfolio():
        hub = app.config["PLATFORM"]
        store = app.config["CHALLENGE"]
        return jsonify(ok=True, items=store.portfolio(hub.current_user_id))

    @app.get("/api/challenge/notifications")
    def challenge_notifications():
        hub = app.config["PLATFORM"]
        store = app.config["CHALLENGE"]
        return jsonify(ok=True, notifications=store.list_notifications(hub.current_user_id))

    @app.post("/api/challenge/notifications/<note_id>/read")
    def challenge_notification_read(note_id: str):
        hub = app.config["PLATFORM"]
        store = app.config["CHALLENGE"]
        note = store.mark_notification_read(hub.current_user_id, note_id)
        if not note:
            return jsonify(ok=False, error="没有这条通知。"), 404
        return jsonify(ok=True, notification=note)

    @app.get("/api/challenge/feishu")
    def challenge_feishu_get():
        hub = app.config["PLATFORM"]
        store = app.config["CHALLENGE"]
        return jsonify(ok=True, feishu=store.get_feishu(hub.current_user_id))

    @app.post("/api/challenge/feishu")
    def challenge_feishu_save():
        hub = app.config["PLATFORM"]
        store = app.config["CHALLENGE"]
        data = request.get_json(silent=True) or {}
        secret = data.get("secret")
        try:
            feishu = store.save_feishu(
                hub.current_user_id,
                str(data.get("webhook") or ""),
                None if secret is None else str(secret),
            )
            if data.get("clear_secret"):
                feishu = store.clear_feishu_secret(hub.current_user_id)
        except challenge_lab.ChallengeError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        hub.audit("challenge.feishu", "保存飞书连接")
        return jsonify(ok=True, feishu=feishu)

    @app.post("/api/challenge/feishu/test")
    def challenge_feishu_test():
        hub = app.config["PLATFORM"]
        store = app.config["CHALLENGE"]
        try:
            result = store.test_feishu(hub.current_user_id)
        except challenge_lab.ChallengeError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        hub.audit("challenge.feishu", "发送测试消息：" + ("成功" if result["sent"] else "失败"))
        return jsonify(ok=True, **result)

    @app.post("/api/challenge/feishu/disconnect")
    def challenge_feishu_disconnect():
        hub = app.config["PLATFORM"]
        store = app.config["CHALLENGE"]
        feishu = store.disconnect_feishu(hub.current_user_id)
        hub.audit("challenge.feishu", "断开飞书连接")
        return jsonify(ok=True, feishu=feishu)

    @app.post("/api/challenge/notifications/<note_id>/feishu-retry")
    def challenge_feishu_retry(note_id: str):
        hub = app.config["PLATFORM"]
        store = app.config["CHALLENGE"]
        try:
            result = store.retry_feishu(hub.current_user_id, note_id)
        except challenge_lab.ChallengeError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        if result is None:
            return jsonify(ok=False, error="没有这条通知。"), 404
        return jsonify(ok=True, **result)


    @app.get("/api/workflows/meeting/meta")
    def workflow_meeting_meta():
        return jsonify(
            ok=True,
            max_steps=meeting_workflow.MAX_STEPS,
            max_seconds=meeting_workflow.MAX_SECONDS,
            roles=meeting_workflow.ROLE_SPECS,
            skills=meeting_workflow.SKILL_INSTRUCTIONS,
            limits_note=f"步数上限 {meeting_workflow.MAX_STEPS}，总时间上限 {meeting_workflow.MAX_SECONDS} 秒",
        )

    @app.get("/api/workflows/meeting")
    def workflow_meeting_list():
        store = app.config["WORKFLOWS"]
        live = [r.public() for r in store.runs.values()]
        saved = store.load_all()
        # 内存中的覆盖同 id
        by_id = {item["id"]: item for item in saved}
        for item in live:
            by_id[item["id"]] = item
        items = sorted(by_id.values(), key=lambda x: x.get("created_at") or "", reverse=True)
        return jsonify(ok=True, workflows=items[:50])

    @app.get("/api/workflows/meeting/<workflow_id>")
    def workflow_meeting_detail(workflow_id: str):
        store = app.config["WORKFLOWS"]
        run = store.runs.get(workflow_id)
        if run is not None:
            return jsonify(ok=True, workflow=run.public())
        payload = store.get_payload(workflow_id)
        if not payload:
            return jsonify(ok=False, error="没有这条工作流记录。"), 404
        public = {k: v for k, v in payload.items() if not str(k).startswith("_")}
        return jsonify(ok=True, workflow=public)

    @app.post("/api/workflows/meeting/upload")
    def workflow_meeting_upload():
        hub = app.config["PLATFORM"]
        if not hub.can("run_task"):
            return jsonify(ok=False, error="当前用户不能上传材料。", code="forbidden"), 403
        uploaded = request.files.get("file")
        if uploaded is None or not uploaded.filename:
            return jsonify(ok=False, error="先选择要上传的材料。"), 400
        raw_name = Path(uploaded.filename).name
        safe = "".join(ch for ch in raw_name if ch not in '<>:"/\\|?*').strip() or "材料.txt"
        workspace = app.config["WORKSPACE_STATE"].get()
        folder = workspace / "会议材料"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / safe
        data = uploaded.read()
        if len(data) > 5_000_000:
            return jsonify(ok=False, error="单个材料不要超过 5MB。"), 400
        target.write_bytes(data)
        rel = tools.relative(workspace, target)
        hub.audit("workflow.upload", rel)
        return jsonify(ok=True, material={"name": safe, "path": rel, "bytes": len(data)})

    @app.get("/api/workflows/meeting/workspace-files")
    def workflow_meeting_workspace_files():
        workspace = app.config["WORKSPACE_STATE"].get()
        root = workspace.resolve()
        items = []
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            try:
                rel = path.resolve().relative_to(root)
            except ValueError:
                continue
            if any(part.startswith(".") for part in rel.parts):
                continue
            if rel.suffix.lower() not in {".md", ".markdown", ".txt", ".docx", ".pdf", ".xlsx"}:
                continue
            items.append({"name": path.name, "path": rel.as_posix(), "bytes": path.stat().st_size})
            if len(items) >= 200:
                break
        return jsonify(ok=True, files=items)

    @app.post("/api/workflows/meeting/start")
    def workflow_meeting_start():
        hub = app.config["PLATFORM"]
        if not hub.can("run_task"):
            return jsonify(ok=False, error="当前用户不能启动工作流。", code="forbidden"), 403
        body = request.get_json(silent=True) or {}
        materials = body.get("materials") or []
        if not isinstance(materials, list):
            return jsonify(ok=False, error="materials 格式不对。"), 400
        cleaned = []
        for item in materials:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "").strip()
            name = str(item.get("name") or path).strip() or path
            if path:
                cleaned.append({"name": name, "path": path})
        title = str(body.get("title") or "").strip()
        demo_slow = bool(body.get("demo_slow"))
        run = meeting_workflow.create_run(cleaned, title=title)
        store = app.config["WORKFLOWS"]
        store.runs[run.id] = run
        store.save(run)
        hub.audit("workflow.start", f"{run.id} / {run.title}")
        workspace = app.config["WORKSPACE_STATE"].get()

        def _job(active: meeting_workflow.WorkflowRun) -> None:
            meeting_workflow.run_workflow(
                active,
                workspace,
                store,
                step_pause=0.35 if demo_slow else 0.0,
                model_caller=app.config.get("WORKFLOW_MODEL_CALLER"),
            )

        threading.Thread(target=_job, args=(run,), daemon=True).start()
        return jsonify(ok=True, workflow=run.public())

    @app.post("/api/workflows/meeting/<workflow_id>/interrupt")
    def workflow_meeting_interrupt(workflow_id: str):
        hub = app.config["PLATFORM"]
        if not hub.can("run_task"):
            return jsonify(ok=False, error="当前用户不能中断工作流。", code="forbidden"), 403
        store = app.config["WORKFLOWS"]
        run = store.runs.get(workflow_id)
        if run is None:
            return jsonify(ok=False, error="没有这条正在运行的工作流。"), 404
        meeting_workflow.request_interrupt(run, store)
        hub.audit("workflow.interrupt", workflow_id)
        return jsonify(ok=True, workflow=run.public())

    @app.post("/api/workflows/meeting/<workflow_id>/confirm")
    def workflow_meeting_confirm(workflow_id: str):
        hub = app.config["PLATFORM"]
        if not hub.can("run_task"):
            return jsonify(ok=False, error="当前用户不能确认保存。", code="forbidden"), 403
        store = app.config["WORKFLOWS"]
        run = store.runs.get(workflow_id)
        if run is None:
            payload = store.get_payload(workflow_id)
            if not payload:
                return jsonify(ok=False, error="没有这条工作流记录。"), 404
            return jsonify(ok=False, error="这条记录已结束，不能再确认。"), 400
        body = request.get_json(silent=True) or {}
        approve = bool(body.get("approve"))
        try:
            meeting_workflow.confirm_save(
                run,
                app.config["WORKSPACE_STATE"].get(),
                store,
                approve,
            )
        except meeting_workflow.WorkflowError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        hub.audit("workflow.confirm", f"{workflow_id} / {'保存' if approve else '取消'}")
        return jsonify(ok=True, workflow=run.public())

    return app


def _workspace_public(app: Flask) -> dict:
    current = app.config["WORKSPACE_STATE"].get()
    default = app.config["WORKSPACE_DEFAULT"]
    book = app.config["WORKSPACE_BOOK"]
    return {
        "workspace": str(current),
        "workspace_default": str(default),
        "workspace_is_default": current == default,
        "workspace_warning": app.config.get("WORKSPACE_WARNING") or "",
        "workspaces": book.public(),
        "active_workspace_id": book.active_id,
        "active_workspace_name": book.active_name(),
    }


def _workspace_busy_response():
    return jsonify(
        ok=False,
        error="有任务正在处理或等待确认写入，工作区没有改。请等它结束，或先取消。",
    ), 409


def _persist_book(app: Flask, book, snap) -> bool:
    settings = app.config["WORKSPACE_SETTINGS"]
    if settings is None:
        return True
    try:
        workspace_config.write_book(settings, book)
    except OSError:
        book.restore(*snap)
        return False
    return True


def _resolve_requested_model(app: Flask, requested: str) -> str:
    book = app.config["MODELS"]
    chosen = requested.strip() or book.active
    return resolve_model(chosen, tuple(book.names()))


def _model_note(app: Flask) -> str:
    if _workspace_busy(app):
        return "这一轮仍用原来的模型。"
    return ""


def _models_path(install: Path, workspace, settings_path, models_path) -> Path | None:
    if models_path is not None:
        return Path(models_path)
    if settings_path is not None:
        return Path(settings_path).with_name("models.json")
    if workspace is not None:
        return None
    return install / "models.json"


def _open_history(install: Path, workspace, settings_path, store_path) -> task_store.TaskStore:
    if store_path is not None:
        path = Path(store_path)
    elif settings_path is not None:
        path = Path(settings_path).with_name(task_store.STORE_NAME)
    elif workspace is not None:
        path = None
    else:
        path = install / task_store.STORE_NAME
    return task_store.TaskStore(path)


def _load_tasks(store: task_store.TaskStore, workspace) -> dict:
    loaded: dict[str, Task] = {}
    if store.error:
        return loaded
    try:
        records = store.load_records()
    except task_store.StoreError as exc:
        store.error = str(exc)
        return loaded
    for record in records:
        task = Task.from_record(record, workspace, on_change=store.save_task)
        task.platform = None
        if task.status in {"running", "awaiting_confirmation"}:
            task.status = "interrupted"
            task.pending = None
            task.inflight = False
            task.writing = False
            task.cancel_requested = False
            task.add_event("note", summary="上次关闭时这一步没做完。未确认的内容没有写入。可以在下面接着问。")
        loaded[task.id] = task
    return loaded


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
