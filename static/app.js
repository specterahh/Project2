const TOOL_LABEL = {
  set_plan: "更新计划",
  list_files: "查看工作区",
  read_file: "读取文件",
  fetch_url: "打开链接",
  write_file: "写入文件",
};

const ERROR_TITLE = {
  unreachable: "网关连不上",
  rejected: "密钥被拒绝",
  model: "模型不可用",
  config: "还不能开始",
  gateway: "网关报错",
  limit: "步数到顶了",
};

const TYPE_LABEL = {
  docx: "Word",
  xlsx: "Excel",
  pdf: "PDF",
  markdown: "Markdown",
  md: "Markdown",
  text: "文本",
};

const $ = (id) => document.getElementById(id);

let activeId = null;
let activeTask = null;
let watchToken = 0;
let confirming = false;
let confirmPath = "";
let followupBusy = false;
let cancelling = false;
let workspaceSaving = false;
let modelSaving = false;
let workspaceInfo = null;
let modelInfo = null;

const taskInput = $("task");
const modelSelect = $("model");
const baseInput = $("base-url");
const keyInput = $("api-key");

function loadSettings() {
  try {
    const base = localStorage.getItem("workbuddy.baseUrl");
    const key = sessionStorage.getItem("workbuddy.apiKey");
    if (base) baseInput.value = base;
    if (key) keyInput.value = key;
  } catch (err) {
    /* 隐私模式可能禁用存储，不影响使用 */
  }
}

function saveSettings() {
  try {
    localStorage.setItem("workbuddy.baseUrl", baseInput.value.trim());
    sessionStorage.setItem("workbuddy.apiKey", keyInput.value);
  } catch (err) {
    /* 同上 */
  }
}

async function boot() {
  loadSettings();
  bindPlatformNav();
  bindWorkflowUi();
  try {
    const config = await getJSON("/api/config");
    if (!baseInput.value.trim()) baseInput.value = config.base_url;
    applyModels(config);
    applyWorkspace(config);
    paintHistoryError(config.history_error);
    if (config.model_warning) setModelNote(config.model_warning, true);
    if (config.platform_user) paintCurrentUser(config.platform_user);
  } catch (err) {
    showBanner("页面没有读到配置", "刷新看看。如果刚启动，等一两秒再试。");
  }
  const listed = await refreshList();
  if (listed.length) selectTask(listed[0].id);
  await refreshPlatform();
}

async function getJSON(url, options) {
  const response = await fetch(url, options);
  let data = {};
  try {
    data = await response.json();
  } catch (err) {
    data = { ok: false, error: "页面没有读懂服务器的返回。" };
  }
  if (!response.ok) {
    const error = new Error(data.error || "请求没有成功");
    error.code = data.code || "gateway";
    error.hint = data.hint || "";
    error.status = response.status;
    throw error;
  }
  return data;
}

function postJSON(url, body) {
  return getJSON(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
}

function setWorkspaceNote(text, isError) {
  const note = $("workspace-note");
  note.hidden = !text;
  note.textContent = text || "";
  note.classList.toggle("is-error", !!isError && !!text);
}

function setModelNote(text, isError) {
  const note = $("model-note");
  note.hidden = !text;
  note.textContent = text || "";
  note.classList.toggle("is-error", !!isError && !!text);
}

function paintHistoryError(text) {
  const note = $("history-note");
  note.hidden = !text;
  note.textContent = text || "";
  note.classList.toggle("is-error", !!text);
}

function workspaceButtonsLocked(task) {
  if (workspaceSaving) return true;
  if (!task) return false;
  return task.status === "running" || task.status === "awaiting_confirmation" || !!task.inflight;
}

function paintWorkspaceLock(task) {
  const locked = workspaceButtonsLocked(task);
  ["workspace-save", "workspace-browse", "workspace-reset", "workspace-add", "workspace-path", "workspace-name"].forEach((id) => {
    const node = $(id);
    if (node) node.disabled = locked;
  });
  document.querySelectorAll("[data-ws-action]").forEach((node) => {
    node.disabled = locked;
  });
}

function applyWorkspace(config, note) {
  workspaceInfo = config;
  const name = config.active_workspace_name || "工作区";
  const path = config.workspace || "";
  $("header-workspace-name").textContent = name;
  $("workspace-active-pill").textContent = name;
  $("workspace-path").value = path;
  if (config.workspace_warning) setWorkspaceNote(config.workspace_warning, true);
  else setWorkspaceNote(note || "", false);
  paintWorkspaces(config.workspaces || []);
  paintWorkspaceLock(activeTask);
}

function paintWorkspaces(items) {
  const box = $("workspace-list");
  box.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "还没有工作区。";
    box.appendChild(empty);
    return;
  }
  items.forEach((item) => {
    const card = document.createElement("div");
    card.className = "ws" + (item.active ? " is-active" : "");
    const mark = document.createElement("span");
    mark.className = "ws-mark";
    const body = document.createElement("div");
    body.className = "ws-body";
    const title = document.createElement("span");
    title.className = "ws-name";
    title.textContent = item.name || "工作区";
    const where = document.createElement("span");
    where.className = "ws-path";
    where.textContent = item.path || "";
    body.append(title, where);
    const actions = document.createElement("div");
    actions.className = "row ws-actions";
    if (item.active) {
      const pill = document.createElement("span");
      pill.className = "chip is-live";
      pill.textContent = "使用中";
      actions.appendChild(pill);
    } else {
      const use = document.createElement("button");
      use.type = "button";
      use.className = "ghost tiny";
      use.dataset.wsAction = "switch";
      use.textContent = "改用这个";
      use.onclick = () => changeWorkspace({ action: "switch", id: item.id });
      actions.appendChild(use);
    }
    if (items.length > 1) {
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "ghost tiny danger";
      remove.dataset.wsAction = "remove";
      remove.textContent = "移除";
      remove.onclick = () => {
        const label = item.name || "这个工作区";
        if (!window.confirm("移除「" + label + "」？")) return;
        changeWorkspace({ action: "remove", id: item.id });
      };
      actions.appendChild(remove);
    }
    body.appendChild(actions);
    card.append(mark, body);
    box.appendChild(card);
  });
}

async function saveWorkspace(body) {
  if (workspaceSaving) return;
  workspaceSaving = true;
  paintWorkspaceLock(activeTask);
  try {
    const data = await postJSON("/api/workspace", body);
    applyWorkspace(
      data,
      body.reset ? "已恢复默认。" : "已改用。",
    );
  } catch (err) {
    setWorkspaceNote(err.message, true);
  } finally {
    workspaceSaving = false;
    paintWorkspaceLock(activeTask);
  }
}

async function changeWorkspace(body) {
  if (workspaceSaving) return;
  workspaceSaving = true;
  paintWorkspaceLock(activeTask);
  try {
    const data = await postJSON("/api/workspaces", body);
    const note = body.action === "remove"
      ? "已移除。"
      : body.action === "add"
        ? "已添加。"
        : "已改用。";
    $("workspace-name").value = "";
    applyWorkspace(data, note);
  } catch (err) {
    setWorkspaceNote(err.message, true);
  } finally {
    workspaceSaving = false;
    paintWorkspaceLock(activeTask);
  }
}

async function browseWorkspace() {
  if (workspaceSaving) return;
  workspaceSaving = true;
  paintWorkspaceLock(activeTask);
  try {
    const data = await postJSON("/api/workspace/browse", {});
    if (data.cancelled || !data.path) {
      setWorkspaceNote("没有选择。", false);
      return;
    }
    $("workspace-path").value = data.path;
    setWorkspaceNote("已填入。", false);
  } catch (err) {
    setWorkspaceNote(err.message, true);
  } finally {
    workspaceSaving = false;
    paintWorkspaceLock(activeTask);
  }
}

function applyModels(config) {
  modelInfo = config;
  const options = config.model_options || (config.models || []).map((name) => ({
    name: name,
    temperature: 0.2,
    active: name === config.model,
  }));
  const active = config.model || (options[0] && options[0].name) || "deepseek-flash";
  modelSelect.replaceChildren();
  options.forEach((item) => {
    const option = document.createElement("option");
    option.value = item.name;
    option.textContent = item.name;
    modelSelect.appendChild(option);
  });
  if ([...modelSelect.options].some((option) => option.value === active)) modelSelect.value = active;
  $("header-model-name").textContent = modelSelect.value || active;
  $("model-active-pill").textContent = modelSelect.value || active;
  const current = options.find((item) => item.name === modelSelect.value);
  if (current && document.activeElement !== $("model-temperature")) {
    $("model-temperature").value = String(current.temperature);
  }
  paintModelRows(options);
  paintModelHint();
}

function paintModelRows(options) {
  const box = $("model-list");
  box.replaceChildren();
  options.forEach((item) => {
    const row = document.createElement("div");
    row.className = "model-row" + (item.active ? " is-active" : "");
    const text = document.createElement("p");
    const name = document.createElement("strong");
    name.textContent = item.name;
    text.appendChild(name);
    const actions = document.createElement("div");
    actions.className = "row";
    if (item.active) {
      const pill = document.createElement("span");
      pill.className = "chip is-live";
      pill.textContent = "使用中";
      actions.appendChild(pill);
    } else {
      const use = document.createElement("button");
      use.type = "button";
      use.className = "ghost tiny";
      use.textContent = "改用";
      use.onclick = () => switchModel(item.name);
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "ghost tiny danger";
      remove.textContent = "移除";
      remove.onclick = () => removeModel(item.name);
      actions.append(use, remove);
    }
    text.appendChild(actions);
    row.appendChild(text);
    box.appendChild(row);
  });
}

function paintModelHint() {
  const note = $("model-note");
  const busy = activeTask && (activeTask.status === "running" || activeTask.status === "awaiting_confirmation" || activeTask.inflight);
  if (busy && activeTask.model && modelSelect.value && activeTask.model !== modelSelect.value) {
    setModelNote("这一轮仍用「" + activeTask.model + "」。", false);
    return;
  }
  if (note.textContent.indexOf("这一轮仍用") === 0) setModelNote("", false);
}

async function switchModel(name) {
  if (modelSaving || !name) return;
  modelSaving = true;
  try {
    const data = await postJSON("/api/models/active", { name: name });
    applyModels(data);
    if (data.note) setModelNote(data.note, false);
  } catch (err) {
    setModelNote(err.message, true);
  } finally {
    modelSaving = false;
  }
}

async function removeModel(name) {
  if (modelSaving) return;
  modelSaving = true;
  try {
    const data = await postJSON("/api/models/remove", { name: name });
    applyModels(data);
    setModelNote("已移除「" + name + "」。", false);
  } catch (err) {
    setModelNote(err.message, true);
  } finally {
    modelSaving = false;
  }
}

async function addModel() {
  const name = $("model-new").value.trim();
  if (!name || modelSaving) return;
  modelSaving = true;
  try {
    const data = await postJSON("/api/models", { name: name, temperature: $("model-temperature").value });
    $("model-new").value = "";
    applyModels(data);
    setModelNote(data.note || "已添加。", false);
  } catch (err) {
    setModelNote(err.message, true);
  } finally {
    modelSaving = false;
  }
}

async function saveTemperature() {
  if (modelSaving || !modelSelect.value) return;
  modelSaving = true;
  try {
    const data = await postJSON("/api/models/temperature", {
      name: modelSelect.value,
      temperature: $("model-temperature").value,
    });
    applyModels(data);
    setModelNote("已记下。", false);
  } catch (err) {
    setModelNote(err.message, true);
  } finally {
    modelSaving = false;
  }
}

function connectionBody(extra) {
  return Object.assign({
    model: modelSelect.value,
    base_url: baseInput.value.trim(),
    api_key: keyInput.value,
  }, extra);
}

async function startTask() {
  const text = taskInput.value.trim();
  if (!text) {
    showBanner("还不能开始", "先写要做的事。");
    return;
  }
  saveSettings();
  hideBanner();
  $("start").disabled = true;
  try {
    const agentSelect = document.getElementById("task-agent");
    const data = await postJSON("/api/tasks", connectionBody({
      task: text,
      agent_id: agentSelect ? agentSelect.value : "executor",
    }));
    await refreshList();
    selectTask(data.task.id);
  } catch (err) {
    showBanner(ERROR_TITLE[err.code] || "还不能开始", err.message, err.hint);
  } finally {
    $("start").disabled = false;
  }
}

function setFollowupNote(text) {
  const note = $("followup-note");
  note.hidden = !text;
  note.textContent = text || "";
}

async function sendFollowup() {
  if (followupBusy || !activeId) return;
  const text = $("followup").value.trim();
  if (!text) return;
  followupBusy = true;
  saveSettings();
  hideBanner();
  setFollowupNote("");
  $("send-followup").disabled = true;
  try {
    await postJSON("/api/tasks/" + activeId + "/followup", connectionBody({ message: text }));
    $("followup").value = "";
    watch(activeId);
    refreshList();
  } catch (err) {
    if (err.status === 409) setFollowupNote(err.message);
    else showBanner(ERROR_TITLE[err.code] || "追问没有发出去", err.message, err.hint);
    $("send-followup").disabled = false;
  } finally {
    followupBusy = false;
  }
}

async function cancelTask() {
  if (!activeId || cancelling) return;
  cancelling = true;
  $("cancel").disabled = true;
  $("cancel-confirm").disabled = true;
  setFollowupNote("");
  try {
    await postJSON("/api/tasks/" + activeId + "/cancel", {});
  } catch (err) {
    if (err.status !== 409) showBanner("没有取消", err.message);
  } finally {
    cancelling = false;
  }
}

async function decide(approved) {
  if (!activeId || confirming) return;
  confirming = true;
  $("approve").disabled = true;
  $("reject").disabled = true;
  try {
    await postJSON("/api/tasks/" + activeId + "/confirm", {
      approved: approved,
      also_docx: $("also-docx").checked,
    });
  } catch (err) {
    if (err.status !== 409) showBanner("确认没有送出去", err.message);
  } finally {
    confirming = false;
  }
}

function selectTask(id) {
  activeId = id;
  setFollowupNote("");
  $("empty").hidden = true;
  $("work").hidden = false;
  watch(id);
  refreshList();
}

async function watch(id) {
  const token = ++watchToken;
  let seen = "";
  while (token === watchToken && activeId === id) {
    let data;
    try {
      data = await getJSON("/api/tasks/" + id);
    } catch (err) {
      showBanner("没有读到任务", err.message);
      return;
    }
    if (token !== watchToken) return;
    render(data.task);
    const marker = [data.task.status, data.task.phase, data.task.status_label, data.task.turns, (data.task.deliverables || []).length].join("|");
    if (marker !== seen) {
      seen = marker;
      await refreshList(data.task);
      if (token !== watchToken) return;
    }
    const stillBusy = data.task.status === "running"
      || data.task.status === "awaiting_confirmation"
      || data.task.inflight;
    if (!stillBusy) return;
    await sleep(400);
  }
}

function render(task) {
  activeTask = task;
  $("task-title").textContent = task.title || "任务";
  $("task-meta").textContent = taskMeta(task);
  const status = $("task-status");
  const label = statusLabel(task);
  status.textContent = label;
  status.className = "status" + statusClass(task);
  paintPhases(task);
  paintPlan(task.plan || [], task);
  paintTimeline(task.events || []);
  paintConfirm(task);
  paintFiles(task);
  paintPreview(task.preview);
  const busy = task.status === "running" || task.status === "awaiting_confirmation";
  $("send-followup").disabled = busy || !!task.inflight || followupBusy;
  $("cancel").hidden = !busy;
  if (!cancelling) {
    $("cancel").disabled = false;
    $("cancel-confirm").disabled = false;
  }
  if (task.error) showBanner(ERROR_TITLE[task.error.code] || "出错了", task.error.message, task.error.hint);
  else if (task.history_error) showBanner("任务记录没记下", task.history_error);
  else hideBanner();
  paintWorkspaceLock(task);
  paintModelHint();
}

function taskMeta(task) {
  const parts = [
    task.workspace_name || "工作区",
    task.model || "",
    task.created_at || "",
  ];
  if (task.turns > 1) parts.push("第 " + task.turns + " 轮");
  return parts.filter(Boolean).join(" · ");
}

function statusLabel(task) {
  if (task.status_label) return task.status_label;
  if (task.status === "awaiting_confirmation") return "等待你确认写入";
  if (task.status === "delivered") return "已交付";
  if (task.status === "answered") return "已回答";
  if (task.status === "no_file") return "未生成文件";
  if (task.status === "cancelled") return "已取消";
  if (task.status === "interrupted") return "上次没跑完";
  if (task.status === "error") return "出错了";
  if (task.phase === "acting") return "正在执行";
  if (task.phase === "delivering") return "正在整理交付";
  return "正在规划";
}

function statusClass(task) {
  if (task.status === "delivered") return " is-done";
  if (task.status === "error") return " is-error";
  if (task.status === "awaiting_confirmation" || task.status === "interrupted") return " is-wait";
  if (task.status === "running") return " is-live";
  return " is-quiet";
}

function paintPhases(task) {
  const order = ["planning", "acting", "delivering"];
  const current = Math.max(0, order.indexOf(task.phase));
  const live = task.status === "running" || task.status === "awaiting_confirmation";
  document.querySelectorAll("#phases li").forEach((item, index) => {
    let done = false;
    if (task.status === "delivered") done = true;
    else if (task.status === "answered" || task.status === "no_file") done = index < 2;
    else if (live || task.status === "interrupted") done = index < current;
    item.classList.toggle("is-done", done);
    item.classList.toggle("is-current", live && index === current);
  });
}

function paintPlan(steps, task) {
  const list = $("plan");
  list.replaceChildren();
  if (!steps.length) {
    const item = document.createElement("li");
    item.className = "muted";
    item.textContent = "还没有步骤";
    list.appendChild(item);
    return;
  }
  const index = Math.max(0, Number(task && task.plan_index) || 0);
  const live = task && (task.status === "running" || task.status === "awaiting_confirmation");
  const settled = task && (
    task.status === "delivered"
    || task.status === "answered"
    || task.status === "no_file"
    || task.status === "cancelled"
    || task.status === "interrupted"
  );
  steps.forEach((step, stepIndex) => {
    const item = document.createElement("li");
    item.textContent = step;
    const current = !!(live && stepIndex === index);
    item.classList.toggle("is-current", current);
    item.classList.toggle("is-done", !current && (settled || stepIndex < index));
    list.appendChild(item);
  });
}

function paintTimeline(events) {
  const list = $("timeline");
  list.replaceChildren();
  events.forEach((event) => {
    if (event.kind === "phase" || event.kind === "plan") return;
    const item = document.createElement("li");
    const kind = document.createElement("span");
    kind.className = "kind";
    kind.textContent = (event.at || "") + "  " + eventTitle(event);
    const body = document.createElement("p");
    body.textContent = eventBody(event);
    item.append(kind, body);
    list.appendChild(item);
  });
  if (!list.childElementCount) {
    const item = document.createElement("li");
    item.className = "muted";
    item.textContent = "还没有动作";
    list.appendChild(item);
  }
}

function eventTitle(event) {
  if (event.kind === "knowledge") return event.summary || "知识库检索";
  if (event.kind === "user") return "任务";
  if (event.kind === "assistant") return "说明";
  if (event.kind === "note") return (event.summary || "").includes("取消") ? "取消" : "记录";
  if (event.kind === "error") return "出错";
  if (event.kind === "tool") return TOOL_LABEL[event.name] || event.name || "工具";
  if (event.kind === "handoff") return "智能体交接";
  return "记录";
}

function eventBody(event) {
  let text = "";
  if (event.kind === "tool" || event.kind === "note" || event.kind === "handoff") text = event.summary || "";
  else if (event.kind === "error") text = [event.message, event.hint].filter(Boolean).join(" ");
  else text = event.content || "";
  if (event.verify === "ok") text = text ? text + " · 已核对" : "已核对";
  if (event.verify === "fail") text = text ? text + " · 没对上" : "没对上";
  return text;
}

function paintConfirm(task) {
  const box = $("confirm");
  const pending = task.pending_write;
  if (task.status !== "awaiting_confirmation" || !pending) {
    box.hidden = true;
    confirmPath = "";
    return;
  }
  box.hidden = false;
  const files = Array.isArray(pending.files) ? pending.files : [];
  const creates = files.filter((file) => file.action !== "overwrite");
  const overwrites = files.filter((file) => file.action === "overwrite");
  const fileBox = $("confirm-files");
  fileBox.replaceChildren();
  appendFileGroup(fileBox, "新建", creates);
  appendFileGroup(fileBox, "覆盖", overwrites);
  const kind = $("confirm-kind");
  const label = pending.format_label || TYPE_LABEL[pending.format] || "";
  kind.hidden = !label;
  kind.className = "type type-" + (pending.format || "text");
  kind.textContent = label;
  $("confirm-title").textContent = "写入前确认";
  const facts = [];
  if (pending.workspace) facts.push(pending.workspace);
  if (pending.binary && pending.bytes) facts.push(formatSize(pending.bytes));
  else if (!pending.binary) {
    const full = pending.content != null ? pending.content : (pending.preview || "");
    const chars = pending.chars != null ? pending.chars : full.length;
    facts.push(chars + " 字");
  }
  const meta = facts.join(" · ");
  $("confirm-meta").textContent = pending.note ? (meta ? meta + " " + pending.note : pending.note) : meta;
  paintConfirmBody(pending);
  const optional = files.some((file) => file.optional);
  $("docx-toggle").hidden = !!pending.binary || !optional;
  if (confirmPath !== pending.path) {
    confirmPath = pending.path || "";
    $("also-docx").checked = !!pending.also_docx;
  }
  if (!confirming) {
    $("approve").disabled = false;
    $("reject").disabled = false;
  }
}

function paintConfirmBody(pending) {
  const view = $("confirm-view");
  const pre = $("confirm-preview");
  view.replaceChildren();
  const blocks = Array.isArray(pending.blocks) ? pending.blocks : [];
  if (pending.binary && blocks.length) {
    renderBlocks(view, blocks);
    pre.hidden = true;
    pre.textContent = "";
    return;
  }
  if (!pending.binary && String(pending.path || "").toLowerCase().endsWith(".md")) {
    renderMarkdown(view, pending.content || pending.preview || "");
  }
  pre.hidden = false;
  pre.textContent = pending.content != null ? pending.content : (pending.preview || "");
}

function appendFileGroup(parent, title, files) {
  if (!files.length) return;
  const head = document.createElement("p");
  head.className = "file-group";
  head.textContent = title;
  parent.appendChild(head);
  files.forEach((file) => {
    const line = document.createElement("p");
    line.className = "file-line";
    const badge = document.createElement("span");
    badge.className = "type type-" + (file.kind || "text");
    badge.textContent = TYPE_LABEL[file.kind] || "文件";
    const path = document.createElement("span");
    path.className = "path";
    path.textContent = file.optional ? file.path + "（勾选导出 Word 才写入）" : file.path;
    line.append(badge, path);
    parent.appendChild(line);
  });
}

function paintFiles(task) {
  const box = $("downloads");
  box.replaceChildren();
  const files = task.deliverables || [];
  if (!files.length) {
    const note = document.createElement("p");
    note.className = "muted";
    note.textContent = "还没有文件。";
    box.appendChild(note);
    return;
  }
  files.forEach((file) => {
    const row = document.createElement("div");
    row.className = "file";
    const badge = document.createElement("span");
    const kind = fileKind(file.name);
    badge.className = "type type-" + kind;
    badge.textContent = TYPE_LABEL[kind] || "文件";
    const text = document.createElement("div");
    const link = document.createElement("a");
    link.href = fileHref(task.id, file.name);
    link.textContent = file.name;
    link.setAttribute("download", file.name.split("/").pop());
    const size = document.createElement("small");
    size.textContent = (TYPE_LABEL[kind] || "文件") + " · " + formatSize(file.size);
    text.append(link, size);
    const download = document.createElement("a");
    download.className = "ghost tiny";
    download.href = link.href;
    download.textContent = "下载";
    download.setAttribute("download", file.name.split("/").pop());
    row.append(badge, text, download);
    box.appendChild(row);
  });
}

function fileHref(taskId, name) {
  return "/api/tasks/" + taskId + "/download/" + String(name).split("/").map(encodeURIComponent).join("/");
}

function fileKind(name) {
  const lower = String(name || "").toLowerCase();
  if (lower.endsWith(".docx")) return "docx";
  if (lower.endsWith(".xlsx")) return "xlsx";
  if (lower.endsWith(".pdf")) return "pdf";
  if (lower.endsWith(".md")) return "md";
  return "text";
}

function paintPreview(preview) {
  const box = $("preview");
  box.replaceChildren();
  if (!preview || (!preview.content && !(preview.blocks || []).length)) {
    const note = document.createElement("p");
    note.className = "muted";
    note.textContent = "还没有可以预览的文件。";
    box.appendChild(note);
    return;
  }
  const head = document.createElement("p");
  head.className = "muted";
  const label = preview.format_label || TYPE_LABEL[preview.format] || "";
  head.textContent = label ? label + " · " + preview.name : preview.name;
  box.appendChild(head);
  if (preview.note) {
    const note = document.createElement("p");
    note.className = "hint";
    note.textContent = preview.note;
    box.appendChild(note);
  }
  const blocks = preview.blocks || [];
  if (blocks.length) renderBlocks(box, blocks);
  else if (String(preview.name || "").toLowerCase().endsWith(".md") || preview.format === "markdown") renderMarkdown(box, preview.content);
  else {
    const pre = document.createElement("pre");
    pre.textContent = preview.content || "";
    box.appendChild(pre);
  }
}

function renderBlocks(target, blocks) {
  blocks.forEach((block) => {
    if (block.kind === "table") {
      const wrap = document.createElement("div");
      wrap.className = "table-wrap";
      const caption = document.createElement("p");
      caption.className = "table-caption";
      const count = block.row_count ? "，" + block.row_count + " 行" : "";
      caption.textContent = (block.name || "表格") + count;
      const table = document.createElement("table");
      (block.rows || []).forEach((row, index) => {
        const tr = document.createElement("tr");
        (row || []).forEach((cell) => {
          const td = document.createElement(index === 0 ? "th" : "td");
          td.textContent = cell == null ? "" : String(cell);
          tr.appendChild(td);
        });
        table.appendChild(tr);
      });
      wrap.append(caption, table);
      if (block.truncated) {
        const more = document.createElement("p");
        more.className = "muted";
        more.textContent = "…";
        wrap.appendChild(more);
      }
      target.appendChild(wrap);
      return;
    }
    if (block.kind === "heading") {
      const heading = document.createElement("h3");
      heading.textContent = block.text || "";
      target.appendChild(heading);
      return;
    }
    const paragraph = document.createElement("p");
    paragraph.textContent = block.text || "";
    target.appendChild(paragraph);
  });
}

function renderMarkdown(target, source) {
  const lines = String(source).replace(/\r\n/g, "\n").split("\n");
  let paragraph = [];
  let code = null;
  function flush() {
    if (!paragraph.length) return;
    const node = document.createElement("p");
    node.textContent = paragraph.join(" ");
    target.appendChild(node);
    paragraph = [];
  }
  lines.forEach((line) => {
    if (code) {
      if (line.trim().startsWith("```")) {
        target.appendChild(code);
        code = null;
      } else {
        code.textContent += (code.textContent ? "\n" : "") + line;
      }
      return;
    }
    if (line.trim().startsWith("```")) {
      flush();
      code = document.createElement("pre");
      return;
    }
    const trimmed = line.trim();
    if (!trimmed) {
      flush();
      return;
    }
    const heading = /^(#{1,3})\s+(.*)$/.exec(trimmed);
    if (heading) {
      flush();
      const node = document.createElement("h" + Math.min(4, heading[1].length + 1));
      node.textContent = heading[2];
      target.appendChild(node);
      return;
    }
    if (/^[-*]\s+/.test(trimmed)) {
      flush();
      let list = target.lastElementChild;
      if (!list || list.tagName !== "UL") {
        list = document.createElement("ul");
        target.appendChild(list);
      }
      const item = document.createElement("li");
      item.textContent = trimmed.replace(/^[-*]\s+/, "");
      list.appendChild(item);
      return;
    }
    paragraph.push(trimmed);
  });
  flush();
  if (code) target.appendChild(code);
}

async function refreshList(fresh) {
  let tasks = [];
  try {
    const data = await getJSON("/api/tasks");
    tasks = data.tasks || [];
    paintHistoryError(data.history_error || "");
  } catch (err) {
    paintHistoryError(err.message || "任务记录读不了。");
    return [];
  }
  if (fresh && fresh.id) {
    const artifacts = (fresh.deliverables || []).map((file) => file.name);
    tasks = tasks.map((task) => task.id === fresh.id ? {
      ...task,
      title: fresh.title || task.title,
      status: fresh.status,
      status_label: fresh.status_label,
      phase: fresh.phase,
      model: fresh.model,
      turns: fresh.turns,
      inflight: fresh.inflight,
      workspace_name: fresh.workspace_name || task.workspace_name,
      created_at: fresh.created_at || task.created_at,
      artifacts: artifacts.length ? artifacts : task.artifacts,
    } : task);
  }
  const box = $("task-list");
  box.replaceChildren();
  if (!tasks.length) {
    const note = document.createElement("p");
    note.className = "muted";
    note.textContent = "还没有任务。";
    box.appendChild(note);
    return tasks;
  }
  tasks.forEach((task) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "task-btn" + (task.id === activeId ? " is-active" : "");
    const top = document.createElement("span");
    top.className = "task-top";
    const name = document.createElement("span");
    name.className = "title-line";
    name.textContent = task.title || "任务";
    top.appendChild(name);
    const mid = document.createElement("span");
    mid.className = "task-mid";
    const chip = document.createElement("span");
    chip.className = "chip" + statusClass(task);
    chip.textContent = listStatus(task);
    const meta = document.createElement("span");
    const place = task.workspace_name || "工作区";
    meta.textContent = shortTime(task.created_at) + " · " + place;
    mid.append(chip, meta);
    button.append(top, mid);
    const artifacts = task.artifacts || [];
    if (artifacts.length) {
      const files = document.createElement("span");
      files.className = "task-files";
      artifacts.slice(0, 3).forEach((artifact) => {
        const mini = document.createElement("span");
        mini.className = "mini";
        mini.textContent = artifact;
        files.appendChild(mini);
      });
      if (artifacts.length > 3) {
        const more = document.createElement("span");
        more.className = "mini";
        more.textContent = "等 " + artifacts.length + " 个";
        files.appendChild(more);
      }
      button.appendChild(files);
    }
    button.onclick = () => selectTask(task.id);
    box.appendChild(button);
  });
  return tasks;
}

function listStatus(task) {
  if (task.status_label) return task.status_label;
  if (task.status === "delivered") return "已交付";
  if (task.status === "answered") return "已回答";
  if (task.status === "no_file") return "未生成文件";
  if (task.status === "cancelled") return "已取消";
  if (task.status === "interrupted") return "上次没跑完";
  if (task.status === "error") return "出错";
  if (task.status === "awaiting_confirmation") return "待确认";
  return "进行中";
}

function shortTime(value) {
  const text = String(value || "");
  const match = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}:\d{2})/.exec(text);
  if (!match) return text;
  const year = String(new Date().getFullYear());
  if (match[1] === year) return match[2] + "-" + match[3] + " " + match[4];
  return match[1] + "-" + match[2] + "-" + match[3] + " " + match[4];
}

function formatSize(size) {
  const n = Number(size) || 0;
  if (n < 1024) return n + " 字节";
  return (n / 1024).toFixed(1) + " KB";
}

function showBanner(title, message, hint) {
  const box = $("banner");
  box.hidden = false;
  box.replaceChildren();
  const strong = document.createElement("strong");
  strong.textContent = title || "出错了";
  const text = document.createElement("p");
  text.textContent = [message, hint].filter(Boolean).join(" ");
  box.append(strong, text);
}

function hideBanner() {
  $("banner").hidden = true;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

$("workspace-add").onclick = () => changeWorkspace({
  action: "add",
  name: $("workspace-name").value,
  path: $("workspace-path").value,
});
$("workspace-save").onclick = () => saveWorkspace({ path: $("workspace-path").value });
$("workspace-reset").onclick = () => saveWorkspace({ reset: true });
$("workspace-browse").onclick = browseWorkspace;
$("workspace-path").addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    saveWorkspace({ path: $("workspace-path").value });
  }
});
modelSelect.addEventListener("change", () => switchModel(modelSelect.value));
$("model-add").onclick = addModel;
$("model-new").addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    addModel();
  }
});
$("model-temperature").addEventListener("change", saveTemperature);
$("start").onclick = startTask;
$("send-followup").onclick = sendFollowup;
$("approve").onclick = () => decide(true);
$("reject").onclick = () => decide(false);
$("cancel").onclick = cancelTask;
$("cancel-confirm").onclick = cancelTask;
$("toggle-key").onclick = () => {
  const showing = keyInput.type === "text";
  keyInput.type = showing ? "password" : "text";
  $("toggle-key").textContent = showing ? "显示" : "隐藏";
};
taskInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) startTask();
});
$("followup").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) sendFollowup();
});

boot();


/* ---- 工作平台 ---- */
let platformState = null;
let currentView = "task";

function bindPlatformNav() {
  document.querySelectorAll(".nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });
  const handoffBtn = document.getElementById("handoff-run");
  if (handoffBtn) handoffBtn.addEventListener("click", runHandoff);
  const mcpAdd = document.getElementById("mcp-add");
  if (mcpAdd) mcpAdd.addEventListener("click", addMcp);
  const mcpPing = document.getElementById("mcp-ping");
  if (mcpPing) mcpPing.addEventListener("click", pingMcp);
  const scheduleAdd = document.getElementById("schedule-add");
  if (scheduleAdd) scheduleAdd.addEventListener("click", addSchedule);
  const monitorRefresh = document.getElementById("monitor-refresh");
  if (monitorRefresh) monitorRefresh.addEventListener("click", refreshPlatform);
  const kbUpload = document.getElementById("knowledge-upload");
  if (kbUpload) kbUpload.addEventListener("click", uploadKnowledge);
  const kbFromWs = document.getElementById("knowledge-from-ws");
  if (kbFromWs) kbFromWs.addEventListener("click", addKnowledgeFromWorkspace);
  const kbSync = document.getElementById("knowledge-sync");
  if (kbSync) kbSync.addEventListener("click", syncKnowledge);
  const kbSearch = document.getElementById("knowledge-search");
  if (kbSearch) kbSearch.addEventListener("click", searchKnowledge);
  const kbReplace = document.getElementById("knowledge-replace-file");
  if (kbReplace) kbReplace.addEventListener("change", replaceKnowledgeSelected);
}

function switchView(name) {
  currentView = name || "task";
  document.querySelectorAll(".nav-tab").forEach((btn) => {
    btn.classList.toggle("is-on", btn.dataset.view === currentView);
  });
  const taskView = document.getElementById("view-task");
  if (taskView) taskView.hidden = currentView !== "task";
  ["challenge", "workflow", "agents", "knowledge", "skills", "mcp", "schedules", "users", "monitor"].forEach((key) => {
    const el = document.getElementById("view-" + key);
    if (el) el.hidden = currentView !== key;
  });
  if (currentView === "workflow") refreshWorkflowView();
  else if (currentView === "challenge") refreshChallengeView();
  else if (currentView !== "task") refreshPlatform();
}

function paintCurrentUser(user) {
  const name = document.getElementById("header-user-name");
  if (name && user) name.textContent = user.name || user.id || "—";
}

function setPlatformNote(id, text, isError) {
  const el = document.getElementById(id);
  if (!el) return;
  if (!text) {
    el.hidden = true;
    el.textContent = "";
    el.classList.remove("is-error");
    return;
  }
  el.hidden = false;
  el.textContent = text;
  el.classList.toggle("is-error", !!isError);
}

async function refreshPlatform() {
  try {
    const data = await getJSON("/api/platform");
    platformState = data;
    paintCurrentUser(data.current_user);
    paintAgents(data);
    paintSkills(data);
    paintMcp(data);
    paintSchedules(data);
    paintUsers(data);
    paintMonitor(data);
    await refreshKnowledge();
  } catch (err) {
    setPlatformNote("agents-note", err.message || String(err), true);
  }
}

function paintAgents(data) {
  const box = document.getElementById("agent-list");
  const from = document.getElementById("handoff-from");
  const to = document.getElementById("handoff-to");
  const taskAgent = document.getElementById("task-agent");
  const scheduleAgent = document.getElementById("schedule-agent");
  if (!box) return;
  const agents = data.agents || [];
  box.innerHTML = "";
  const fillSelect = (select) => {
    if (!select) return;
    const current = select.value;
    select.innerHTML = "";
    agents.forEach((agent) => {
      const opt = document.createElement("option");
      opt.value = agent.id;
      opt.textContent = agent.name;
      select.appendChild(opt);
    });
    if ([...select.options].some((o) => o.value === current)) select.value = current;
  };
  fillSelect(from);
  fillSelect(to);
  fillSelect(taskAgent);
  fillSelect(scheduleAgent);
  agents.forEach((agent) => {
    const card = document.createElement("div");
    card.className = "platform-card";
    card.innerHTML = `<h4>${escapeHtml(agent.name)} <span class="chip ${agent.enabled ? "is-live" : "is-off"}">${agent.enabled ? "启用" : "关闭"}</span></h4>
      <p class="meta">${escapeHtml(agent.role)} · ${escapeHtml(agent.description)}</p>`;
    const row = document.createElement("div");
    row.className = "row";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "ghost tiny";
    btn.textContent = agent.enabled ? "关闭" : "启用";
    btn.addEventListener("click", async () => {
      try {
        await postJSON("/api/platform/agents/toggle", { id: agent.id, enabled: !agent.enabled });
        await refreshPlatform();
      } catch (err) {
        setPlatformNote("agents-note", err.message || String(err), true);
      }
    });
    row.appendChild(btn);
    card.appendChild(row);
    box.appendChild(card);
  });
  const handoffs = document.getElementById("handoff-list");
  if (handoffs) {
    handoffs.innerHTML = "";
    const items = data.handoffs || [];
    if (!items.length) {
      handoffs.innerHTML = '<p class="muted">还没有交接。</p>';
    } else {
      items.forEach((item) => {
        const el = document.createElement("div");
        el.className = "handoff-item";
        el.innerHTML = `<div class="when">${escapeHtml(item.at || "")}</div>
          <div><strong>${escapeHtml(item.from_name || item.from_agent)}</strong> → <strong>${escapeHtml(item.to_name || item.to_agent)}</strong></div>
          <div>${escapeHtml(item.reason || "")}</div>
          <div class="meta">任务 ${escapeHtml(item.task_id || "—")}</div>`;
        handoffs.appendChild(el);
      });
    }
  }
}

async function runHandoff() {
  const taskId = (document.getElementById("handoff-task") || {}).value || "";
  const fromAgent = (document.getElementById("handoff-from") || {}).value || "";
  const toAgent = (document.getElementById("handoff-to") || {}).value || "";
  const reason = (document.getElementById("handoff-reason") || {}).value || "";
  try {
    await postJSON("/api/platform/agents/handoff", {
      task_id: taskId.trim(),
      from_agent: fromAgent,
      to_agent: toAgent,
      reason,
    });
    setPlatformNote("agents-note", "交接已记录。", false);
    await refreshPlatform();
    if (taskId.trim() && typeof activeId !== "undefined" && activeId === taskId.trim()) {
      try { await watch(taskId.trim()); } catch (e) {}
    }
  } catch (err) {
    setPlatformNote("agents-note", err.message || String(err), true);
  }
}

function paintSkills(data) {
  const box = document.getElementById("skill-list");
  if (!box) return;
  box.innerHTML = "";
  (data.skills || []).forEach((skill) => {
    const card = document.createElement("div");
    card.className = "platform-card";
    card.innerHTML = `<h4>${escapeHtml(skill.name)} <span class="chip ${skill.enabled ? "is-live" : "is-off"}">${skill.enabled ? "启用" : "关闭"}</span></h4>
      <p class="meta">${escapeHtml(skill.description)}</p>
      <p class="hint">${escapeHtml(skill.instructions)}</p>`;
    const row = document.createElement("div");
    row.className = "row";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "ghost tiny";
    btn.textContent = skill.enabled ? "关闭" : "启用";
    btn.addEventListener("click", async () => {
      try {
        await postJSON("/api/platform/skills/toggle", { id: skill.id, enabled: !skill.enabled });
        setPlatformNote("skills-note", "已更新。下一轮任务会带上当前启用的技能。", false);
        await refreshPlatform();
      } catch (err) {
        setPlatformNote("skills-note", err.message || String(err), true);
      }
    });
    row.appendChild(btn);
    card.appendChild(row);
    box.appendChild(card);
  });
}

function paintMcp(data) {
  const box = document.getElementById("mcp-list");
  const toolsBox = document.getElementById("mcp-tools");
  if (!box) return;
  box.innerHTML = "";
  const tools = [];
  (data.mcp_servers || []).forEach((server) => {
    const card = document.createElement("div");
    card.className = "platform-card";
    card.innerHTML = `<h4>${escapeHtml(server.name)} <span class="chip ${server.enabled ? "is-live" : "is-off"}">${escapeHtml(server.status || "")}</span></h4>
      <p class="meta">${escapeHtml(server.transport)} · ${escapeHtml(server.endpoint)}</p>
      <p class="hint">${escapeHtml(server.note || "")}</p>`;
    const row = document.createElement("div");
    row.className = "row";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "ghost tiny";
    btn.textContent = server.enabled ? "关闭" : "启用";
    btn.addEventListener("click", async () => {
      try {
        await postJSON("/api/platform/mcp/toggle", { id: server.id, enabled: !server.enabled });
        await refreshPlatform();
      } catch (err) {
        setPlatformNote("mcp-note", err.message || String(err), true);
      }
    });
    row.appendChild(btn);
    card.appendChild(row);
    box.appendChild(card);
    (server.tools || []).forEach((tool) => {
      tools.push({ server_id: server.id, server: server.name, enabled: server.enabled, ...tool });
    });
  });
  if (toolsBox) {
    toolsBox.innerHTML = "";
    if (!tools.length) {
      toolsBox.innerHTML = '<p class="muted">还没有工具。</p>';
    } else {
      tools.forEach((tool) => {
        const card = document.createElement("div");
        card.className = "platform-card";
        card.innerHTML = `<h4>${escapeHtml(tool.name)}</h4>
          <p class="meta">${escapeHtml(tool.server)} · ${escapeHtml(tool.description || "")}</p>`;
        if (tool.enabled) {
          const row = document.createElement("div");
          row.className = "row";
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "ghost tiny";
          btn.textContent = "试调用";
          btn.addEventListener("click", async () => {
            try {
              const res = await postJSON("/api/platform/mcp/call", {
                server_id: tool.server_id,
                tool: tool.name,
                arguments: {},
              });
              setPlatformNote("mcp-note", JSON.stringify(res.call?.result || res.call || res, null, 0), false);
              await refreshPlatform();
            } catch (err) {
              setPlatformNote("mcp-note", err.message || String(err), true);
            }
          });
          row.appendChild(btn);
          card.appendChild(row);
        }
        toolsBox.appendChild(card);
      });
    }
  }
}

async function addMcp() {
  const name = (document.getElementById("mcp-name") || {}).value || "";
  const endpoint = (document.getElementById("mcp-endpoint") || {}).value || "";
  const transport = (document.getElementById("mcp-transport") || {}).value || "sse";
  try {
    await postJSON("/api/platform/mcp/add", { name, endpoint, transport });
    setPlatformNote("mcp-note", "已登记。", false);
    document.getElementById("mcp-name").value = "";
    document.getElementById("mcp-endpoint").value = "";
    await refreshPlatform();
  } catch (err) {
    setPlatformNote("mcp-note", err.message || String(err), true);
  }
}

async function pingMcp() {
  const server = (platformState?.mcp_servers || []).find((item) => item.id === "workspace_fs");
  if (!server) {
    setPlatformNote("mcp-note", "没有内置工作区 MCP。", true);
    return;
  }
  try {
    const res = await postJSON("/api/platform/mcp/call", {
      server_id: server.id,
      tool: "mcp_ping",
      arguments: {},
    });
    setPlatformNote("mcp-note", "探测结果：" + JSON.stringify(res.call?.result || res.call), false);
    await refreshPlatform();
  } catch (err) {
    setPlatformNote("mcp-note", err.message || String(err), true);
  }
}

function paintSchedules(data) {
  const box = document.getElementById("schedule-list");
  if (!box) return;
  box.innerHTML = "";
  const items = data.schedules || [];
  if (!items.length) {
    box.innerHTML = '<p class="muted">还没有定时任务。</p>';
    return;
  }
  items.forEach((item) => {
    const card = document.createElement("div");
    card.className = "platform-card";
    card.innerHTML = `<h4>${escapeHtml(item.name)} <span class="chip ${item.enabled ? "is-live" : "is-off"}">${item.enabled ? "启用" : "暂停"}</span></h4>
      <p class="meta">每 ${item.every_minutes} 分钟 · 下次 ${escapeHtml(item.next_run_label || "—")}</p>
      <p class="hint">${escapeHtml(item.prompt)}</p>
      <p class="meta">上次：${escapeHtml(item.last_status || "—")} ${escapeHtml(item.last_run_label || "")}</p>`;
    const row = document.createElement("div");
    row.className = "row";
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "ghost tiny";
    toggle.textContent = item.enabled ? "暂停" : "启用";
    toggle.addEventListener("click", async () => {
      try {
        await postJSON("/api/platform/schedules/toggle", { id: item.id, enabled: !item.enabled });
        await refreshPlatform();
      } catch (err) {
        setPlatformNote("schedules-note", err.message || String(err), true);
      }
    });
    const run = document.createElement("button");
    run.type = "button";
    run.className = "primary tiny";
    run.textContent = "立即执行";
    run.addEventListener("click", async () => {
      try {
        const res = await postJSON("/api/platform/schedules/run", { id: item.id });
        setPlatformNote("schedules-note", "已触发：" + (res.result?.status || "ok"), false);
        await refreshPlatform();
      } catch (err) {
        setPlatformNote("schedules-note", err.message || String(err), true);
      }
    });
    row.appendChild(toggle);
    row.appendChild(run);
    card.appendChild(row);
    box.appendChild(card);
  });
}

async function addSchedule() {
  const name = (document.getElementById("schedule-name") || {}).value || "";
  const prompt = (document.getElementById("schedule-prompt") || {}).value || "";
  const every = (document.getElementById("schedule-minutes") || {}).value || 60;
  const agentId = (document.getElementById("schedule-agent") || {}).value || "executor";
  try {
    await postJSON("/api/platform/schedules", {
      name,
      prompt,
      every_minutes: Number(every),
      agent_id: agentId,
    });
    setPlatformNote("schedules-note", "已添加。", false);
    document.getElementById("schedule-name").value = "";
    document.getElementById("schedule-prompt").value = "";
    await refreshPlatform();
  } catch (err) {
    setPlatformNote("schedules-note", err.message || String(err), true);
  }
}

function paintUsers(data) {
  const box = document.getElementById("user-list");
  if (!box) return;
  box.innerHTML = "";
  (data.users || []).forEach((user) => {
    const card = document.createElement("div");
    card.className = "platform-card";
    const current = data.current_user && data.current_user.id === user.id;
    card.innerHTML = `<h4>${escapeHtml(user.name)} <span class="chip ${current ? "is-live" : "is-off"}">${current ? "当前" : user.role}</span></h4>
      <p class="meta">角色 ${escapeHtml(user.role)} · ${escapeHtml(user.password_hint || "")}</p>`;
    if (!current) {
      const row = document.createElement("div");
      row.className = "row";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "primary tiny";
      btn.textContent = "切换到此用户";
      btn.addEventListener("click", async () => {
        try {
          await postJSON("/api/platform/users/switch", { id: user.id });
          setPlatformNote("users-note", "已切换为 " + user.name, false);
          await refreshPlatform();
        } catch (err) {
          setPlatformNote("users-note", err.message || String(err), true);
        }
      });
      row.appendChild(btn);
      card.appendChild(row);
    }
    box.appendChild(card);
  });
}

function paintMonitor(data) {
  const cards = document.getElementById("monitor-cards");
  const audit = document.getElementById("audit-list");
  if (!cards) return;
  const m = data.monitor || {};
  const store = data.store_stats || {};
  const entries = [
    ["智能体启用", `${m.agents_enabled || 0}/${m.agents_total || 0}`],
    ["技能启用", `${m.skills_enabled || 0}/${m.skills_total || 0}`],
    ["MCP 已连接", `${m.mcp_connected || 0}/${m.mcp_total || 0}`],
    ["定时启用", `${m.schedules_enabled || 0}/${m.schedules_total || 0}`],
    ["任务总数", String(m.tasks_total || 0)],
    ["进行中", String(m.tasks_inflight || 0)],
    ["事件增量写入", String(store.event_write_count || 0)],
    ["整表删除次数", String(store.event_delete_all_count || 0)],
  ];
  cards.innerHTML = "";
  entries.forEach(([label, value]) => {
    const el = document.createElement("div");
    el.className = "monitor-card";
    el.innerHTML = `<span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong>`;
    cards.appendChild(el);
  });
  if (audit) {
    audit.innerHTML = "";
    const items = data.audit || [];
    if (!items.length) {
      audit.innerHTML = '<p class="muted">还没有审计记录。</p>';
    } else {
      items.forEach((item) => {
        const el = document.createElement("div");
        el.className = "audit-item";
        el.innerHTML = `<div class="when">${escapeHtml(item.at || "")} · ${escapeHtml(item.user_name || item.user_id || "")}</div>
          <div><strong>${escapeHtml(item.action || "")}</strong> — ${escapeHtml(item.detail || "")}</div>`;
        audit.appendChild(el);
      });
    }
  }
}


function paintKnowledge(data) {
  const box = document.getElementById("knowledge-list");
  if (!box) return;
  box.innerHTML = "";
  const docs = (data && data.documents) || [];
  if (!docs.length) {
    box.innerHTML = '<p class="muted">还没有文档。上传后，提问时会先检索再回答。</p>';
    return;
  }
  docs.forEach((doc) => {
    const card = document.createElement("div");
    card.className = "platform-card";
    const status = doc.status === "ready" ? "可用" : doc.status === "missing" ? "工作区文件缺失" : (doc.status || "");
    const chip = doc.status === "ready" ? "is-live" : "is-off";
    const sourceLine = doc.source === "workspace"
      ? ("来源：工作区 " + escapeHtml(doc.workspace_rel || ""))
      : "来源：上传副本";
    card.innerHTML = "<h4>" + escapeHtml(doc.name) + ' <span class="chip ' + chip + '">' + escapeHtml(status) + "</span></h4>" +
      '<p class="meta">' + escapeHtml(doc.filename) + " · " + escapeHtml(doc.suffix) + " · " + formatSize(doc.size || 0) + " · " + (doc.chunk_count || 0) + " 段</p>" +
      '<p class="meta">' + sourceLine + " · 更新 " + escapeHtml(doc.updated_at || "") + "</p>" +
      '<p class="hint">' + escapeHtml(doc.note || "") + "</p>";
    const row = document.createElement("div");
    row.className = "row";
    const replaceBtn = document.createElement("button");
    replaceBtn.type = "button";
    replaceBtn.className = "ghost tiny";
    replaceBtn.textContent = "替换更新";
    replaceBtn.addEventListener("click", () => {
      const idInput = document.getElementById("knowledge-replace-id");
      const fileInput = document.getElementById("knowledge-replace-file");
      if (idInput) idInput.value = doc.id;
      if (fileInput) fileInput.click();
    });
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "ghost tiny";
    delBtn.textContent = "删除";
    delBtn.addEventListener("click", async () => {
      if (!window.confirm("从知识库删掉「" + doc.name + "」？")) return;
      try {
        await postJSON("/api/knowledge/delete", { id: doc.id });
        setPlatformNote("knowledge-note", "已删除。", false);
        await refreshKnowledge();
      } catch (err) {
        setPlatformNote("knowledge-note", err.message || String(err), true);
      }
    });
    row.appendChild(replaceBtn);
    row.appendChild(delBtn);
    card.appendChild(row);
    box.appendChild(card);
  });
}

async function uploadKnowledge() {
  const fileInput = document.getElementById("knowledge-file");
  const nameInput = document.getElementById("knowledge-name");
  if (!fileInput || !fileInput.files || !fileInput.files[0]) {
    setPlatformNote("knowledge-note", "先选择要加入的文档。", true);
    return;
  }
  const body = new FormData();
  body.append("file", fileInput.files[0]);
  if (nameInput && nameInput.value.trim()) body.append("name", nameInput.value.trim());
  try {
    const res = await fetch("/api/knowledge/upload", { method: "POST", body });
    const data = await res.json();
    if (!res.ok || data.ok === false) throw new Error(data.error || "上传失败");
    setPlatformNote("knowledge-note", "已加入知识库。", false);
    fileInput.value = "";
    if (nameInput) nameInput.value = "";
    paintKnowledge(data);
  } catch (err) {
    setPlatformNote("knowledge-note", err.message || String(err), true);
  }
}

async function addKnowledgeFromWorkspace() {
  const pathInput = document.getElementById("knowledge-ws-path");
  const nameInput = document.getElementById("knowledge-ws-name");
  const rel = ((pathInput && pathInput.value) || "").trim();
  if (!rel) {
    setPlatformNote("knowledge-note", "先填写工作区里的相对路径。", true);
    return;
  }
  try {
    await postJSON("/api/knowledge/from_workspace", {
      path: rel,
      name: ((nameInput && nameInput.value) || "").trim(),
    });
    setPlatformNote("knowledge-note", "已从工作区加入。工作区文件改了或删了，点同步或下次检索时会跟着更新。", false);
    if (pathInput) pathInput.value = "";
    if (nameInput) nameInput.value = "";
    await refreshKnowledge();
  } catch (err) {
    setPlatformNote("knowledge-note", err.message || String(err), true);
  }
}

async function syncKnowledge() {
  try {
    const data = await postJSON("/api/knowledge/sync", {});
    const n = (data.changed || []).length;
    setPlatformNote("knowledge-note", n ? ("已同步 " + n + " 份。") : "没有需要同步的变化。", false);
    paintKnowledge(data);
  } catch (err) {
    setPlatformNote("knowledge-note", err.message || String(err), true);
  }
}

async function searchKnowledge() {
  const q = document.getElementById("knowledge-query");
  const box = document.getElementById("knowledge-search-result");
  const query = ((q && q.value) || "").trim();
  if (!query) {
    setPlatformNote("knowledge-note", "先写要检索的内容。", true);
    return;
  }
  try {
    const data = await postJSON("/api/knowledge/search", { query });
    if (box) {
      box.hidden = false;
      box.textContent = data.message || JSON.stringify(data.hits || [], null, 2);
    }
    setPlatformNote("knowledge-note", data.hits && data.hits.length ? ("找到 " + data.hits.length + " 条。") : "未找到相关资料。", false);
  } catch (err) {
    setPlatformNote("knowledge-note", err.message || String(err), true);
  }
}

async function replaceKnowledgeSelected() {
  const idInput = document.getElementById("knowledge-replace-id");
  const fileInput = document.getElementById("knowledge-replace-file");
  if (!idInput || !fileInput || !fileInput.files || !fileInput.files[0]) return;
  const body = new FormData();
  body.append("id", idInput.value);
  body.append("file", fileInput.files[0]);
  try {
    const res = await fetch("/api/knowledge/replace", { method: "POST", body });
    const data = await res.json();
    if (!res.ok || data.ok === false) throw new Error(data.error || "替换失败");
    setPlatformNote("knowledge-note", "已替换并更新索引。", false);
    fileInput.value = "";
    idInput.value = "";
    paintKnowledge(data);
  } catch (err) {
    setPlatformNote("knowledge-note", err.message || String(err), true);
  }
}

async function refreshKnowledge() {
  try {
    const data = await getJSON("/api/knowledge");
    paintKnowledge(data);
  } catch (err) {
    setPlatformNote("knowledge-note", err.message || String(err), true);
  }
}

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

/* --- meeting workflow UI --- */
let workflowState = null;
let workflowSelected = [];
let workflowTimer = null;
let workflowMeta = null;

function bindWorkflowUi() {
  const upload = document.getElementById("workflow-upload");
  if (upload) upload.addEventListener("click", uploadWorkflowMaterial);
  bindChallengeUi();
  const refresh = document.getElementById("workflow-refresh-files");
  if (refresh) refresh.addEventListener("click", refreshWorkflowFiles);
  const start = document.getElementById("workflow-start");
  if (start) start.addEventListener("click", startWorkflow);
  const interrupt = document.getElementById("workflow-interrupt");
  if (interrupt) interrupt.addEventListener("click", interruptWorkflow);
  const approve = document.getElementById("workflow-approve");
  if (approve) approve.addEventListener("click", () => confirmWorkflow(true));
  const reject = document.getElementById("workflow-reject");
  if (reject) reject.addEventListener("click", () => confirmWorkflow(false));
}

async function ensureWorkflowMeta() {
  if (workflowMeta) return workflowMeta;
  workflowMeta = await getJSON("/api/workflows/meeting/meta");
  const limits = document.getElementById("workflow-limits");
  if (limits) {
    limits.textContent = workflowMeta.limits_note || ("步数上限 " + workflowMeta.max_steps + "，总时间上限 " + workflowMeta.max_seconds + " 秒");
  }
  paintWorkflowRoles(workflowMeta);
  return workflowMeta;
}

function paintWorkflowRoles(meta) {
  const box = document.getElementById("workflow-roles");
  if (!box) return;
  box.innerHTML = "";
  const roles = meta.roles || {};
  ["researcher", "writer", "reviewer"].forEach((id) => {
    const role = roles[id];
    if (!role) return;
    const card = document.createElement("div");
    card.className = "platform-card";
    const skill = (meta.skills && meta.skills[id]) || "";
    card.innerHTML = "<h4>" + escapeHtml(role.name) + "</h4>"
      + '<p class="meta">' + escapeHtml(role.duty) + "</p>"
      + '<p class="hint">交接给下一棒需含：' + escapeHtml((role.handoff_must_include || []).join("、")) + "</p>"
      + '<p class="hint">' + escapeHtml(skill) + "</p>";
    box.appendChild(card);
  });
}

function setWorkflowNote(text, isError) {
  setPlatformNote("workflow-note", text, isError);
}

function paintSelectedMaterials() {
  const box = document.getElementById("workflow-selected");
  if (!box) return;
  box.innerHTML = "";
  if (!workflowSelected.length) {
    box.innerHTML = '<p class="muted">还没选材料。</p>';
    return;
  }
  workflowSelected.forEach((item, idx) => {
    const row = document.createElement("div");
    row.className = "platform-card";
    row.innerHTML = "<strong>" + escapeHtml(item.name) + "</strong>"
      + '<p class="meta">' + escapeHtml(item.path) + "</p>";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "ghost";
    btn.textContent = "移除";
    btn.addEventListener("click", () => {
      workflowSelected.splice(idx, 1);
      paintSelectedMaterials();
    });
    const actions = document.createElement("div");
    actions.className = "row";
    actions.appendChild(btn);
    row.appendChild(actions);
    box.appendChild(row);
  });
}

async function refreshWorkflowFiles() {
  try {
    const data = await getJSON("/api/workflows/meeting/workspace-files");
    const box = document.getElementById("workflow-files");
    if (!box) return;
    box.innerHTML = "";
    (data.files || []).forEach((file) => {
      const row = document.createElement("div");
      row.className = "platform-card";
      row.innerHTML = "<strong>" + escapeHtml(file.name) + "</strong>"
        + '<p class="meta">' + escapeHtml(file.path) + " · " + file.bytes + " 字节</p>";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "ghost";
      btn.textContent = "加入本次材料";
      btn.addEventListener("click", () => {
        if (!workflowSelected.some((x) => x.path === file.path)) {
          workflowSelected.push({ name: file.name, path: file.path });
          paintSelectedMaterials();
        }
      });
      const actions = document.createElement("div");
      actions.className = "row";
      actions.appendChild(btn);
      row.appendChild(actions);
      box.appendChild(row);
    });
    if (!(data.files || []).length) {
      box.innerHTML = '<p class="muted">工作区里还没有可用的 md/txt/docx/pdf/xlsx。</p>';
    }
  } catch (err) {
    setWorkflowNote(err.message || String(err), true);
  }
}

async function uploadWorkflowMaterial() {
  const input = document.getElementById("workflow-file");
  if (!input || !input.files || !input.files[0]) {
    setWorkflowNote("先选择要上传的文件。", true);
    return;
  }
  const body = new FormData();
  body.append("file", input.files[0]);
  try {
    const response = await fetch("/api/workflows/meeting/upload", { method: "POST", body });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "上传失败");
    workflowSelected.push(data.material);
    paintSelectedMaterials();
    input.value = "";
    setWorkflowNote("已上传并加入本次材料。", false);
    await refreshWorkflowFiles();
  } catch (err) {
    setWorkflowNote(err.message || String(err), true);
  }
}

async function startWorkflow() {
  try {
    await ensureWorkflowMeta();
    const title = (document.getElementById("workflow-title") || {}).value || "";
    const data = await postJSON("/api/workflows/meeting/start", {
      title,
      materials: workflowSelected,
    });
    workflowState = data.workflow;
    paintWorkflow(workflowState);
    setWorkflowNote("已开始。过程会写在下面。", false);
    startWorkflowPolling();
  } catch (err) {
    setWorkflowNote(err.message || String(err), true);
  }
}

async function interruptWorkflow() {
  if (!workflowState || !workflowState.id) return;
  try {
    const data = await postJSON("/api/workflows/meeting/" + workflowState.id + "/interrupt", {});
    workflowState = data.workflow;
    paintWorkflow(workflowState);
    setWorkflowNote("已请求中断。", false);
  } catch (err) {
    setWorkflowNote(err.message || String(err), true);
  }
}

async function confirmWorkflow(approve) {
  if (!workflowState || !workflowState.id) return;
  try {
    const data = await postJSON("/api/workflows/meeting/" + workflowState.id + "/confirm", { approve });
    workflowState = data.workflow;
    paintWorkflow(workflowState);
    setWorkflowNote(approve ? "已保存到工作区。" : "已取消保存。", false);
    stopWorkflowPolling();
    await refreshWorkflowHistory();
  } catch (err) {
    setWorkflowNote(err.message || String(err), true);
  }
}

function startWorkflowPolling() {
  stopWorkflowPolling();
  workflowTimer = setInterval(async () => {
    if (!workflowState || !workflowState.id) return;
    try {
      const data = await getJSON("/api/workflows/meeting/" + workflowState.id);
      workflowState = data.workflow;
      paintWorkflow(workflowState);
      if (workflowState.status !== "running" && workflowState.status !== "queued") {
        if (workflowState.status !== "awaiting_confirmation") stopWorkflowPolling();
        await refreshWorkflowHistory();
      }
    } catch (err) {
      /* ignore poll errors */
    }
  }, 600);
}

function stopWorkflowPolling() {
  if (workflowTimer) {
    clearInterval(workflowTimer);
    workflowTimer = null;
  }
}

const WORKFLOW_STATUS_LABELS = {
  queued: "排队中",
  running: "执行中",
  awaiting_confirmation: "等待你确认保存",
  failed: "未通过",
  interrupted: "已中断",
  saved: "已保存",
  rejected: "已取消保存",
};

const WORKFLOW_ROLE_LABELS = {
  researcher: "材料研读",
  writer: "文稿撰写",
  reviewer: "核对审阅",
};

function workflowStatusLabel(status) {
  return WORKFLOW_STATUS_LABELS[status] || status || "";
}

function paintWorkflow(wf) {
  const status = document.getElementById("workflow-status");
  const interrupt = document.getElementById("workflow-interrupt");
  if (interrupt) interrupt.disabled = !(wf && wf.status === "running");
  if (status && wf) {
    status.innerHTML = "<p><strong>状态</strong> " + escapeHtml(workflowStatusLabel(wf.status))
      + " · 步骤 " + wf.steps_used + "/" + wf.max_steps
      + " · 已用 " + wf.elapsed_seconds + " / " + wf.max_seconds + " 秒"
      + (wf.model_calls ? " · 模型调用 " + wf.model_calls + " 次" + (wf.model_name ? "（" + escapeHtml(wf.model_name) + "）" : "") : "")
      + "</p>"
      + '<p class="meta">' + escapeHtml(wf.limits_note || "") + "</p>"
      + (wf.current_role ? '<p class="meta">当前角色：' + escapeHtml(WORKFLOW_ROLE_LABELS[wf.current_role] || wf.current_role) + "</p>" : "")
      + (wf.stop_reason ? '<p class="hint">' + escapeHtml(wf.stop_reason) + "</p>" : "");
  }
  const handoffs = document.getElementById("workflow-handoffs");
  if (handoffs) {
    handoffs.innerHTML = "";
    (wf.handoffs || []).forEach((h) => {
      const el = document.createElement("div");
      el.className = "platform-card";
      const keys = Object.keys(h.payload || {});
      el.innerHTML = "<h4>" + escapeHtml(h.from_name) + " → " + escapeHtml(h.to_name) + "</h4>"
        + '<p class="meta">' + escapeHtml(h.reason) + " · " + escapeHtml(h.at) + "</p>"
        + '<p class="hint">交接字段：' + escapeHtml(keys.join("、") || "无") + "</p>";
      handoffs.appendChild(el);
    });
    if (!(wf.handoffs || []).length) handoffs.innerHTML = '<p class="muted">还没有交接。</p>';
  }
  const acceptance = document.getElementById("workflow-acceptance");
  if (acceptance) {
    acceptance.innerHTML = "";
    const acc = wf.acceptance || null;
    if (!acc || !acc.checks) {
      acceptance.innerHTML = '<p class="muted">还没验收。</p>';
    } else {
      const head = document.createElement("div");
      head.className = "platform-card";
      head.innerHTML = "<h4>" + escapeHtml(acc.summary || "")
        + ' <span class="chip ' + (acc.passed ? "is-live" : "is-off") + '">'
        + (acc.passed ? "通过" : "未通过") + "</span></h4>";
      acceptance.appendChild(head);
      (acc.checks || []).forEach((c) => {
        const el = document.createElement("div");
        el.className = "platform-card";
        el.innerHTML = "<strong>" + escapeHtml(c.name) + "</strong> "
          + '<span class="chip ' + (c.passed ? "is-live" : "is-off") + '">'
          + (c.passed ? "通过" : "未通过") + "</span>"
          + '<p class="meta">' + escapeHtml(c.detail || "") + "</p>";
        acceptance.appendChild(el);
      });
    }
  }
  const minutes = document.getElementById("workflow-minutes");
  const todos = document.getElementById("workflow-todos");
  if (minutes) minutes.textContent = (wf.draft && wf.draft.minutes_md) || "";
  if (todos) todos.textContent = (wf.draft && wf.draft.todos_md) || "";
  const box = document.getElementById("workflow-confirm-box");
  const msg = document.getElementById("workflow-confirm-msg");
  if (box) {
    const show = wf.status === "awaiting_confirmation" && wf.acceptance && wf.acceptance.passed && wf.pending_save;
    box.hidden = !show;
    if (msg && wf.pending_save) msg.textContent = wf.pending_save.message || "";
  }
  const events = document.getElementById("workflow-events");
  if (events) {
    events.innerHTML = "";
    (wf.events || []).slice().reverse().forEach((ev) => {
      const el = document.createElement("div");
      el.className = "platform-card";
      el.innerHTML = '<p class="meta">#' + ev.id + " · " + escapeHtml(ev.kind)
        + " · " + escapeHtml(ev.at || "") + "</p>"
        + "<p>" + escapeHtml(ev.summary || "") + "</p>";
      events.appendChild(el);
    });
  }
}

async function refreshWorkflowHistory() {
  try {
    const data = await getJSON("/api/workflows/meeting");
    const box = document.getElementById("workflow-history");
    if (!box) return;
    box.innerHTML = "";
    (data.workflows || []).forEach((item) => {
      const el = document.createElement("div");
      el.className = "platform-card";
      el.innerHTML = "<h4>" + escapeHtml(item.title || item.id)
        + ' <span class="chip">' + escapeHtml(workflowStatusLabel(item.status)) + "</span></h4>"
        + '<p class="meta">' + escapeHtml(item.created_at || "")
        + " · 步骤 " + (item.steps_used || 0) + "/" + (item.max_steps || "") + "</p>";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "ghost";
      btn.textContent = "查看";
      btn.addEventListener("click", async () => {
        const detail = await getJSON("/api/workflows/meeting/" + item.id);
        workflowState = detail.workflow;
        paintWorkflow(workflowState);
      });
      const row = document.createElement("div");
      row.className = "row";
      row.appendChild(btn);
      el.appendChild(row);
      box.appendChild(el);
    });
    if (!(data.workflows || []).length) box.innerHTML = '<p class="muted">还没有历史。</p>';
  } catch (err) {
    /* ignore */
  }
}

async function refreshWorkflowView() {
  await ensureWorkflowMeta();
  paintSelectedMaterials();
  await refreshWorkflowFiles();
  await refreshWorkflowHistory();
  if (workflowState) paintWorkflow(workflowState);
}



let challengeState = {
  panel: "tasks",
  challenges: [],
  dimensions: [],
  selectedId: "",
  lastSubmission: null,
};

function setChallengeNote(text, isError) {
  setPlatformNote("challenge-note", text, isError);
}

function switchChallengePanel(name) {
  challengeState.panel = name || "tasks";
  document.querySelectorAll("#challenge-subnav [data-challenge-panel]").forEach((btn) => {
    btn.classList.toggle("is-live", btn.dataset.challengePanel === challengeState.panel);
  });
  ["tasks", "submit", "records", "portfolio", "profile", "notices"].forEach((key) => {
    const el = document.getElementById("challenge-panel-" + key);
    if (el) el.hidden = challengeState.panel !== key;
  });
  if (challengeState.panel === "tasks") paintChallengeTasks();
  if (challengeState.panel === "submit") paintChallengeSubmitForm();
  if (challengeState.panel === "records") refreshChallengeRecords();
  if (challengeState.panel === "portfolio") refreshChallengePortfolio();
  if (challengeState.panel === "profile") refreshChallengeProfile();
  if (challengeState.panel === "notices") {
    refreshChallengeNotices();
    refreshChallengeFeishu();
  }
}

async function refreshChallengeView() {
  try {
    const meta = await getJSON("/api/challenge/meta");
    challengeState.challenges = meta.challenges || [];
    challengeState.dimensions = meta.dimensions || [];
    if (!challengeState.selectedId && challengeState.challenges.length) {
      challengeState.selectedId = challengeState.challenges[0].id;
    }
    switchChallengePanel(challengeState.panel || "tasks");
    await refreshChallengeBell();
  } catch (err) {
    setChallengeNote(err.message || String(err), true);
  }
}

function paintChallengeTasks() {
  const box = document.getElementById("challenge-task-list");
  if (!box) return;
  box.innerHTML = "";
  (challengeState.challenges || []).forEach((ch) => {
    const el = document.createElement("div");
    el.className = "platform-card";
    el.innerHTML = "<h4>" + escapeHtml(ch.name) + "</h4>"
      + '<p class="meta">' + escapeHtml(ch.summary || "") + "</p>";
    const row = document.createElement("div");
    row.className = "row";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "primary";
    btn.textContent = "查看要求";
    btn.addEventListener("click", () => showChallengeDetail(ch.id));
    row.appendChild(btn);
    el.appendChild(row);
    box.appendChild(el);
  });
}

async function showChallengeDetail(id) {
  try {
    const data = await getJSON("/api/challenge/challenges/" + encodeURIComponent(id));
    const ch = data.challenge;
    challengeState.selectedId = ch.id;
    const detail = document.getElementById("challenge-task-detail");
    if (!detail) return;
    detail.hidden = false;
    document.getElementById("challenge-detail-name").textContent = ch.name || "";
    document.getElementById("challenge-detail-summary").textContent = ch.summary || "";
    document.getElementById("challenge-detail-requirements").textContent = ch.requirements || "";
    document.getElementById("challenge-detail-rubric").textContent = ch.rubric || "";
  } catch (err) {
    setChallengeNote(err.message || String(err), true);
  }
}

function paintChallengeSubmitForm() {
  const sel = document.getElementById("challenge-submit-id");
  if (!sel) return;
  const current = challengeState.selectedId || sel.value;
  sel.innerHTML = "";
  (challengeState.challenges || []).forEach((ch) => {
    const opt = document.createElement("option");
    opt.value = ch.id;
    opt.textContent = ch.name;
    sel.appendChild(opt);
  });
  if (current) sel.value = current;
}

function challengeStatusLabel(item) {
  if (item && item.status_label) return item.status_label;
  const map = { reviewed: "已评审", demo: "演示", reviewing: "评审中" };
  return map[(item && item.status) || ""] || "未知";
}

function renderReviewBlock(submission, mount) {
  if (!mount) return;
  mount.innerHTML = "";
  if (!submission) {
    mount.innerHTML = '<p class="muted">还没有结果。</p>';
    return;
  }
  const review = submission.review || {};
  const card = document.createElement("div");
  card.className = "platform-card";
  const modeLabel = review.mode === "demo" ? "演示结果" : "AI 评审";
  card.innerHTML = "<h4>" + escapeHtml(submission.challenge_name || "")
    + ' <span class="chip">' + escapeHtml(modeLabel) + "</span></h4>"
    + '<p class="meta">' + escapeHtml(submission.created_at || "")
    + " · " + escapeHtml(submission.student_name || "")
    + " · " + escapeHtml(submission.student_no || "") + "</p>"
    + "<p>" + escapeHtml(review.summary || "") + "</p>";
  mount.appendChild(card);

  const scores = document.createElement("div");
  scores.className = "challenge-score-grid";
  (review.dimensions || []).forEach((d) => {
    const el = document.createElement("div");
    el.className = "platform-card";
    el.innerHTML = "<strong>" + escapeHtml(d.name || "") + "</strong>"
      + '<p class="meta">分数 ' + escapeHtml(String(d.score ?? "")) + " / 10</p>"
      + "<p>" + escapeHtml(d.comment || "") + "</p>";
    scores.appendChild(el);
  });
  mount.appendChild(scores);

  const sugg = document.createElement("div");
  sugg.className = "platform-card";
  sugg.innerHTML = "<h4>改进建议</h4>";
  const ul = document.createElement("ul");
  (review.suggestions || []).forEach((s) => {
    const li = document.createElement("li");
    li.textContent = s;
    ul.appendChild(li);
  });
  if (!(review.suggestions || []).length) {
    const li = document.createElement("li");
    li.textContent = "无";
    ul.appendChild(li);
  }
  sugg.appendChild(ul);
  mount.appendChild(sugg);

  const scope = review.scope || {};
  const scopeCard = document.createElement("div");
  scopeCard.className = "platform-card";
  const files = (scope.files_read || []).join("、") || "无";
  const skipped = (scope.skipped || []).slice(0, 12).map((s) => {
    if (typeof s === "string") return s;
    return (s.path || "") + (s.reason ? "（" + s.reason + "）" : "");
  }).join("、") || "无";
  scopeCard.innerHTML = "<h4>评审范围</h4>"
    + '<p class="meta">提交 ' + escapeHtml(scope.commit_sha || "（无仓库提交）") + "</p>"
    + "<p>仓库：" + escapeHtml(scope.repo_url || submission.repo_url || "无") + "</p>"
    + "<p>分支：" + escapeHtml(scope.default_branch || submission.default_branch || "无") + "</p>"
    + "<p>已读文件：" + escapeHtml(files) + "</p>"
    + "<p>跳过：" + escapeHtml(skipped) + "</p>"
    + "<p>字符数：" + escapeHtml(String(scope.chars_read || 0))
    + " / " + escapeHtml(String(scope.max_chars || "")) + "</p>"
    + "<p>" + escapeHtml(scope.note || "仅静态阅读，不运行提交的代码。") + "</p>";
  mount.appendChild(scopeCard);

  if (submission.repo_url || submission.how_to_run || submission.known_issues) {
    const meta = document.createElement("div");
    meta.className = "platform-card";
    meta.innerHTML = "<h4>提交内容</h4>"
      + "<p>仓库：" + escapeHtml(submission.repo_url || "无") + "</p>"
      + "<p>启动和测试：" + escapeHtml(submission.how_to_run || "未填") + "</p>"
      + "<p>已知问题：" + escapeHtml(submission.known_issues || "未填") + "</p>";
    mount.appendChild(meta);
  }
}

async function submitChallenge() {
  setChallengeNote("", false);
  const payload = {
    challenge_id: document.getElementById("challenge-submit-id").value,
    repo_url: document.getElementById("challenge-repo").value.trim(),
    pasted_source: document.getElementById("challenge-source").value,
    how_to_run: document.getElementById("challenge-howto").value,
    known_issues: document.getElementById("challenge-issues").value,
  };
  const btn = document.getElementById("challenge-submit-btn");
  if (btn) btn.disabled = true;
  try {
    const data = await postJSON("/api/challenge/submit", payload);
    challengeState.lastSubmission = data.submission;
    challengeState.selectedId = payload.challenge_id;
    renderReviewBlock(data.submission, document.getElementById("challenge-submit-result"));
    const fs = (data.submission && data.submission.feishu) || {};
    if (fs.status === "failed") {
      setChallengeNote("提交完成，评审结果如下。飞书发送失败，可在通知里重试发送。", true);
    } else if (fs.status === "sent") {
      setChallengeNote("提交完成，评审结果如下。已发送到飞书。", false);
    } else {
      setChallengeNote("提交完成，评审结果如下。", false);
    }
    await refreshChallengeBell();
  } catch (err) {
    setChallengeNote(err.message || String(err), true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function refreshChallengeRecords() {
  const box = document.getElementById("challenge-record-list");
  const detail = document.getElementById("challenge-record-detail");
  if (!box) return;
  box.innerHTML = "";
  if (detail) detail.innerHTML = "";
  try {
    const data = await getJSON("/api/challenge/submissions");
    const list = data.submissions || [];
    if (!list.length) {
      box.innerHTML = '<p class="muted">还没有提交。</p>';
      return;
    }
    list.forEach((item) => {
      const el = document.createElement("div");
      el.className = "platform-card";
      el.innerHTML = "<h4>" + escapeHtml(item.challenge_name || item.id)
        + ' <span class="chip">' + escapeHtml(challengeStatusLabel(item)) + "</span></h4>"
        + '<p class="meta">' + escapeHtml(item.created_at || "") + "</p>";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "ghost";
      btn.textContent = "查看评审";
      btn.addEventListener("click", async () => {
        try {
          const detailData = await getJSON("/api/challenge/submissions/" + item.id);
          renderReviewBlock(detailData.submission, detail);
        } catch (err) {
          setChallengeNote(err.message || String(err), true);
        }
      });
      const row = document.createElement("div");
      row.className = "row";
      row.appendChild(btn);
      el.appendChild(row);
      box.appendChild(el);
    });
  } catch (err) {
    setChallengeNote(err.message || String(err), true);
  }
}

async function refreshChallengePortfolio() {
  const box = document.getElementById("challenge-portfolio-list");
  const detail = document.getElementById("challenge-portfolio-detail");
  if (!box) return;
  box.innerHTML = "";
  if (detail) detail.innerHTML = "";
  try {
    const data = await getJSON("/api/challenge/portfolio");
    const list = data.items || [];
    if (!list.length) {
      box.innerHTML = '<p class="muted">还没有作品。</p>';
      return;
    }
    list.forEach((item) => {
      const el = document.createElement("div");
      el.className = "platform-card";
      const dims = ((item.review || {}).dimensions || [])
        .map((d) => d.name + " " + d.score)
        .join(" · ");
      el.innerHTML = "<h4>" + escapeHtml(item.challenge_name || item.id) + "</h4>"
        + '<p class="meta">' + escapeHtml(item.created_at || "") + "</p>"
        + "<p>" + escapeHtml(dims) + "</p>";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "ghost";
      btn.textContent = "查看";
      btn.addEventListener("click", async () => {
        try {
          const detailData = await getJSON("/api/challenge/submissions/" + item.id);
          renderReviewBlock(detailData.submission, detail);
        } catch (err) {
          setChallengeNote(err.message || String(err), true);
        }
      });
      const row = document.createElement("div");
      row.className = "row";
      row.appendChild(btn);
      el.appendChild(row);
      box.appendChild(el);
    });
  } catch (err) {
    setChallengeNote(err.message || String(err), true);
  }
}

async function refreshChallengeProfile() {
  try {
    const data = await getJSON("/api/challenge/profile");
    const p = data.profile || {};
    const name = document.getElementById("challenge-profile-name");
    const sid = document.getElementById("challenge-profile-sid");
    if (name) name.value = p.name || "";
    if (sid) sid.value = p.student_id || "";
  } catch (err) {
    setChallengeNote(err.message || String(err), true);
  }
}

async function saveChallengeProfile() {
  try {
    await postJSON("/api/challenge/profile", {
      name: document.getElementById("challenge-profile-name").value,
      student_id: document.getElementById("challenge-profile-sid").value,
    });
    setChallengeNote("个人中心已保存。", false);
  } catch (err) {
    setChallengeNote(err.message || String(err), true);
  }
}

async function refreshChallengeNotices() {
  const box = document.getElementById("challenge-notice-list");
  if (!box) return;
  box.innerHTML = "";
  try {
    const data = await getJSON("/api/challenge/notifications");
    const list = data.notifications || [];
    if (!list.length) {
      box.innerHTML = '<p class="muted">暂无通知。</p>';
      return;
    }
    list.forEach((n) => {
      const el = document.createElement("div");
      el.className = "platform-card";
      el.innerHTML = "<h4>" + escapeHtml(n.title || "通知")
        + (n.read ? "" : ' <span class="chip is-live">未读</span>') + "</h4>"
        + '<p class="meta">' + escapeHtml(n.created_at || "") + "</p>"
        + "<p>" + escapeHtml(n.body || "") + "</p>";
      if (n.feishu_label) {
        const fl = document.createElement("p");
        fl.className = "meta";
        fl.textContent = n.feishu_label + (n.feishu_status === "failed" && n.feishu_error ? "：" + n.feishu_error : "");
        el.appendChild(fl);
      }
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "primary";
      btn.textContent = "打开结果";
      btn.addEventListener("click", async () => {
        try {
          if (!n.read) {
            await postJSON("/api/challenge/notifications/" + n.id + "/read", {});
          }
          const detailData = await getJSON("/api/challenge/submissions/" + n.submission_id);
          switchChallengePanel("records");
          renderReviewBlock(detailData.submission, document.getElementById("challenge-record-detail"));
          await refreshChallengeBell();
          await refreshChallengeNotices();
        } catch (err) {
          setChallengeNote(err.message || String(err), true);
        }
      });
      const row = document.createElement("div");
      row.className = "row";
      row.appendChild(btn);
      if (n.feishu_status === "failed") {
        const retry = document.createElement("button");
        retry.type = "button";
        retry.className = "ghost";
        retry.textContent = "重试发送";
        retry.addEventListener("click", async () => {
          retry.disabled = true;
          try {
            const res = await postJSON("/api/challenge/notifications/" + n.id + "/feishu-retry", {});
            const d = res.delivery || {};
            setFeishuNote(d.status === "sent" ? "已发送到飞书。" : ("飞书发送失败" + (d.error ? "：" + d.error : "。")), d.status !== "sent");
            await refreshChallengeNotices();
            await refreshChallengeFeishu();
          } catch (err) {
            setFeishuNote(feishuClientError(err), true);
          } finally {
            retry.disabled = false;
          }
        });
        row.appendChild(retry);
      }
      el.appendChild(row);
      box.appendChild(el);
    });
  } catch (err) {
    setChallengeNote(err.message || String(err), true);
  }
}

function feishuClientError(err) {
  const text = err && err.message ? String(err.message) : "";
  if (/[\u4e00-\u9fff]/.test(text) && !/[A-Za-z]/.test(text)) return text;
  if (err && err.status) return "操作没有成功，请检查填写内容后再试。";
  return "连接办公助手失败，请稍后刷新页面再试。";
}

function setFeishuNote(text, isError) {
  setPlatformNote("challenge-feishu-note", text, isError);
}

function paintChallengeFeishu(feishu) {
  const f = feishu || {};
  const chip = document.getElementById("challenge-feishu-status");
  if (chip) {
    chip.textContent = f.status_label || "未连接";
    chip.classList.toggle("is-live", f.status === "connected");
  }
  const saved = document.getElementById("challenge-feishu-saved");
  if (saved) {
    if (f.connected && f.webhook_masked) {
      saved.hidden = false;
      saved.textContent = "已保存：" + f.webhook_masked + (f.has_secret ? "，已保存签名校验密钥" : "");
    } else {
      saved.hidden = true;
      saved.textContent = "";
    }
  }
  if (f.status === "failed" && f.last_error) {
    setFeishuNote("发送失败：" + f.last_error, true);
  }
}

async function refreshChallengeFeishu() {
  try {
    const data = await getJSON("/api/challenge/feishu");
    paintChallengeFeishu(data.feishu);
  } catch (err) {
    setFeishuNote(feishuClientError(err), true);
  }
}

async function saveChallengeFeishu() {
  const webhookEl = document.getElementById("challenge-feishu-webhook");
  const secretEl = document.getElementById("challenge-feishu-secret");
  try {
    const data = await postJSON("/api/challenge/feishu", {
      webhook: webhookEl ? webhookEl.value.trim() : "",
      secret: secretEl ? secretEl.value.trim() : "",
    });
    if (webhookEl) webhookEl.value = "";
    if (secretEl) secretEl.value = "";
    paintChallengeFeishu(data.feishu);
    setFeishuNote("飞书连接已保存。", false);
  } catch (err) {
    setFeishuNote(feishuClientError(err), true);
  }
}

async function testChallengeFeishu() {
  try {
    const data = await postJSON("/api/challenge/feishu/test", {});
    paintChallengeFeishu(data.feishu);
    if (data.sent) setFeishuNote("测试消息已发送。", false);
    else setFeishuNote("发送失败" + (data.error ? "：" + data.error : "。"), true);
  } catch (err) {
    setFeishuNote(feishuClientError(err), true);
  }
}

async function disconnectChallengeFeishu() {
  try {
    const data = await postJSON("/api/challenge/feishu/disconnect", {});
    const webhookEl = document.getElementById("challenge-feishu-webhook");
    const secretEl = document.getElementById("challenge-feishu-secret");
    if (webhookEl) webhookEl.value = "";
    if (secretEl) secretEl.value = "";
    paintChallengeFeishu(data.feishu);
    setFeishuNote("已断开飞书连接。", false);
  } catch (err) {
    setFeishuNote(feishuClientError(err), true);
  }
}

async function refreshChallengeBell() {
  const bell = document.getElementById("challenge-bell");
  const count = document.getElementById("challenge-bell-count");
  if (!bell || !count) return;
  try {
    const data = await getJSON("/api/challenge/notifications");
    const unread = (data.notifications || []).filter((n) => !n.read).length;
    count.textContent = String(unread);
    bell.hidden = unread <= 0;
  } catch (err) {
    bell.hidden = true;
  }
}

function bindChallengeUi() {
  document.querySelectorAll("#challenge-subnav [data-challenge-panel]").forEach((btn) => {
    btn.addEventListener("click", () => switchChallengePanel(btn.dataset.challengePanel));
  });
  const go = document.getElementById("challenge-go-submit");
  if (go) {
    go.addEventListener("click", () => {
      paintChallengeSubmitForm();
      switchChallengePanel("submit");
    });
  }
  const submitBtn = document.getElementById("challenge-submit-btn");
  if (submitBtn) submitBtn.addEventListener("click", submitChallenge);
  const saveBtn = document.getElementById("challenge-profile-save");
  if (saveBtn) saveBtn.addEventListener("click", saveChallengeProfile);
  const fsSave = document.getElementById("challenge-feishu-save");
  if (fsSave) fsSave.addEventListener("click", saveChallengeFeishu);
  const fsTest = document.getElementById("challenge-feishu-test");
  if (fsTest) fsTest.addEventListener("click", testChallengeFeishu);
  const fsOff = document.getElementById("challenge-feishu-disconnect");
  if (fsOff) fsOff.addEventListener("click", disconnectChallengeFeishu);
  const fsHelp = document.getElementById("challenge-feishu-help");
  const fsGuide = document.getElementById("challenge-feishu-guide");
  const fsHelpWrap = document.getElementById("challenge-feishu-help-wrap");
  if (fsHelp && fsGuide && fsHelpWrap) {
    fsHelp.addEventListener("click", (event) => {
      if (event.button !== 0) return;
      fsHelpWrap.classList.add("is-dismissed");
      if (!fsGuide.open) fsGuide.showModal();
      fsHelp.setAttribute("aria-expanded", "true");
      document.getElementById("challenge-feishu-guide-body").scrollTop = 0;
    });
    ["challenge-feishu-guide-close", "challenge-feishu-guide-done"].forEach((id) => {
      const closeBtn = document.getElementById(id);
      if (closeBtn) closeBtn.addEventListener("click", () => fsGuide.close());
    });
    fsGuide.addEventListener("close", () => {
      fsHelp.setAttribute("aria-expanded", "false");
      fsHelp.focus({ preventScroll: true });
    });
    fsHelpWrap.addEventListener("mouseleave", () => fsHelpWrap.classList.remove("is-dismissed"));
    fsHelp.addEventListener("blur", () => fsHelpWrap.classList.remove("is-dismissed"));
  }
  const bell = document.getElementById("challenge-bell");
  if (bell) {
    bell.addEventListener("click", () => {
      switchView("challenge");
      switchChallengePanel("notices");
    });
  }
}

