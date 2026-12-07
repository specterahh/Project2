const EXAMPLE = "读工作区里的示例-会议记录.txt，整理成一份给客户运维负责人的一页说明，保存为会议纪要.md。不要写内部系统名，也不要编造记录里没有的数字。";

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
  try {
    const config = await getJSON("/api/config");
    if (!baseInput.value.trim()) baseInput.value = config.base_url;
    applyModels(config);
    applyWorkspace(config);
    paintHistoryError(config.history_error);
    if (config.model_warning) setModelNote(config.model_warning, true);
    if (config.has_env_key) {
      $("key-hint").textContent = "本机已经配置了 NEWAPI_API_KEY。输入框留空就用那一把；填了则以输入框为准。密钥不会写进仓库，也不会写进任务记录。";
    }
  } catch (err) {
    showBanner("页面没有读到配置", "刷新看看。如果刚启动，等一两秒再试。");
  }
  const listed = await refreshList();
  if (listed.length) selectTask(listed[0].id);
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
  note.textContent = text || "";
  note.classList.toggle("is-error", !!isError);
}

function setModelNote(text, isError) {
  const note = $("model-note");
  if (text) note.textContent = text;
  note.classList.toggle("is-error", !!isError && !!text);
}

function paintHistoryError(text) {
  const note = $("history-note");
  if (text) {
    note.textContent = text;
    note.classList.add("is-error");
    return;
  }
  note.classList.remove("is-error");
  if (!note.dataset.custom) {
    note.textContent = "做过的事会留在这里，关掉再打开也还在。标成「使用中」的工作区，是现在读写用的那一个。";
  }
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
  else if (note) setWorkspaceNote(note, false);
  else setWorkspaceNote("读取、写入、确认、下载和追问都用标成使用中的这一个。列表会记住。", false);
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
        if (!window.confirm("从列表里移除「" + label + "」？文件夹里的文件还在。")) return;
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
      body.reset
        ? "已恢复默认文件夹。重启之后还是这个。"
        : "已改用这个文件夹。读取、写入、确认、下载和追问都会用它。重启之后还在。",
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
      ? "已从列表移除。文件夹里的文件还在。"
      : body.action === "add"
        ? "已添加，并改用这个工作区。"
        : "已改用这个工作区。";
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
      setWorkspaceNote("没有选择文件夹。可以在上面直接填路径。", false);
      return;
    }
    $("workspace-path").value = data.path;
    setWorkspaceNote("已填入选中的文件夹。点添加工作区或保存路径后才会改。", false);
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
  if (!activeTask || !modelSelect.value) return;
  const busy = activeTask.status === "running" || activeTask.status === "awaiting_confirmation" || activeTask.inflight;
  if (activeTask.model && activeTask.model !== modelSelect.value) {
    if (busy) {
      setModelNote("这一轮仍用「" + activeTask.model + "」。换模型从下一次追问或新任务开始。", false);
      return;
    }
    setModelNote("这条任务上次用的是「" + activeTask.model + "」。点继续会改用「" + modelSelect.value + "」。", false);
    return;
  }
  if (busy) setModelNote("这一轮用的是「" + activeTask.model + "」。现在改模型，要等这一轮结束。", false);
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
    setModelNote("温度已记下。下一次任务用这个。", false);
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
    const data = await postJSON("/api/tasks", connectionBody({ task: text }));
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
  paintPlan(task.plan || []);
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

function paintPlan(steps) {
  const list = $("plan");
  list.replaceChildren();
  if (!steps.length) {
    const item = document.createElement("li");
    item.className = "muted";
    item.textContent = "还没有步骤";
    list.appendChild(item);
    return;
  }
  steps.forEach((step) => {
    const item = document.createElement("li");
    item.textContent = step;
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
  if (event.kind === "user") return "任务";
  if (event.kind === "assistant") return "说明";
  if (event.kind === "note") return (event.summary || "").includes("取消") ? "取消" : "记录";
  if (event.kind === "error") return "出错";
  if (event.kind === "tool") return TOOL_LABEL[event.name] || event.name || "工具";
  return "记录";
}

function eventBody(event) {
  if (event.kind === "tool" || event.kind === "note") return event.summary || "";
  if (event.kind === "error") return [event.message, event.hint].filter(Boolean).join(" ");
  return event.content || "";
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
  const title = overwrites.length ? "写入前确认，下面有文件会被覆盖" : "写入前确认，下面的文件都会新建";
  $("confirm-title").textContent = label ? label + " · " + title : title;
  const where = pending.workspace ? "工作区：" + pending.workspace + "。" : "";
  if (pending.binary) {
    const size = pending.bytes ? "约 " + formatSize(pending.bytes) + "。" : "";
    $("confirm-meta").textContent = where + size + (pending.note || "确认后按这一份写入，不会再生成。");
  } else {
    const full = pending.content != null ? pending.content : (pending.preview || "");
    const chars = pending.chars != null ? pending.chars : full.length;
    $("confirm-meta").textContent = where + "共 " + chars + " 字。下面是将要保存的全文，确认后按这份写入，不会重新生成。先不写的话，文件保持原样。"
      + (pending.note ? " " + pending.note : "");
  }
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
    note.textContent = "确认写入之后，文件会出现在这里。";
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
        more.textContent = "只显示前几行。确认写入的是完整表格。";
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
$("example").onclick = () => { taskInput.value = EXAMPLE; taskInput.focus(); };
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
