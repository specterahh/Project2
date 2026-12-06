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

const $ = (id) => document.getElementById(id);

let activeId = null;
let activeTask = null;
let watchToken = 0;
let confirming = false;
let confirmPath = "";
let followupBusy = false;
let cancelling = false;
let workspaceSaving = false;

const taskInput = $("task");
const modelSelect = $("model");
const baseInput = $("base-url");
const keyInput = $("api-key");

function loadSettings() {
  try {
    const model = localStorage.getItem("workbuddy.model");
    const base = localStorage.getItem("workbuddy.baseUrl");
    const key = sessionStorage.getItem("workbuddy.apiKey");
    if (model) modelSelect.value = model;
    if (base) baseInput.value = base;
    if (key) keyInput.value = key;
  } catch (err) {
    /* 隐私模式可能禁用存储，不影响使用 */
  }
}

function saveSettings() {
  try {
    localStorage.setItem("workbuddy.model", modelSelect.value);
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
    if (!localStorage.getItem("workbuddy.model") && config.model) modelSelect.value = config.model;
    applyWorkspace(config);
    if (config.has_env_key) {
      $("key-hint").textContent = "本机已经配置了 NEWAPI_API_KEY。输入框留空就用那一把；填了则以输入框为准。密钥不会写进仓库。";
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

function setWorkspaceNote(text, isError) {
  const note = $("workspace-note");
  note.textContent = text || "";
  note.classList.toggle("is-error", !!isError);
}

function defaultWorkspaceNote(config) {
  const tail = "读取、写入、确认、下载和追问都用这个文件夹。关掉窗口后选择还在，任务记录不会留下。";
  if (config.workspace_is_default) return "当前是默认文件夹。" + tail;
  return "当前是已保存的文件夹。" + tail;
}

function applyWorkspace(config, note) {
  const path = config.workspace || "";
  $("workspace-header").textContent = path ? "工作区 " + path : "工作区";
  $("workspace-path").value = path;
  if (config.workspace_warning) setWorkspaceNote(config.workspace_warning, true);
  else if (note) setWorkspaceNote(note, false);
  else setWorkspaceNote(defaultWorkspaceNote(config), false);
}

function workspaceButtonsLocked(task) {
  if (workspaceSaving) return true;
  if (!task) return false;
  return task.status === "running" || task.status === "awaiting_confirmation" || !!task.inflight;
}

function paintWorkspaceLock(task) {
  const locked = workspaceButtonsLocked(task);
  ["workspace-save", "workspace-browse", "workspace-reset", "workspace-path"].forEach((id) => {
    const node = $(id);
    if (node) node.disabled = locked;
  });
}

async function saveWorkspace(body) {
  if (workspaceSaving) return;
  workspaceSaving = true;
  paintWorkspaceLock(activeTask);
  try {
    const data = await getJSON("/api/workspace", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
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

async function browseWorkspace() {
  if (workspaceSaving) return;
  workspaceSaving = true;
  paintWorkspaceLock(activeTask);
  try {
    const data = await getJSON("/api/workspace/browse", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    if (data.cancelled || !data.path) {
      setWorkspaceNote("没有选择文件夹。可以在上面直接填路径。", false);
      return;
    }
    $("workspace-path").value = data.path;
    setWorkspaceNote("已填入选中的文件夹。点保存路径后才会改。", false);
  } catch (err) {
    setWorkspaceNote(err.message, true);
  } finally {
    workspaceSaving = false;
    paintWorkspaceLock(activeTask);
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
    const data = await getJSON("/api/tasks", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(connectionBody({ task: text })),
    });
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
    await getJSON("/api/tasks/" + activeId + "/followup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(connectionBody({ message: text })),
    });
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
    await getJSON("/api/tasks/" + activeId + "/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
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
    await getJSON("/api/tasks/" + activeId + "/confirm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ approved: approved, also_docx: $("also-docx").checked }),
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
    const marker = [data.task.status, data.task.phase, data.task.status_label, data.task.turns].join("|");
    if (marker !== seen) {
      seen = marker;
      await refreshList();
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
  else hideBanner();
  paintWorkspaceLock(task);
}

function statusLabel(task) {
  if (task.status_label) return task.status_label;
  if (task.status === "awaiting_confirmation") return "等待你确认写入";
  if (task.status === "delivered") return "已交付";
  if (task.status === "answered") return "已回答";
  if (task.status === "no_file") return "未生成文件";
  if (task.status === "cancelled") return "已取消";
  if (task.status === "error") return "出错了";
  if (task.phase === "acting") return "正在执行";
  if (task.phase === "delivering") return "正在整理交付";
  return "正在规划";
}

function statusClass(task) {
  if (task.status === "delivered") return " is-done";
  if (task.status === "error") return " is-error";
  if (task.status === "awaiting_confirmation") return " is-wait";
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
    else if (live) done = index < current;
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
  if (event.kind === "note") return (event.summary || "").includes("取消") ? "取消" : "接口";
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
  $("confirm-title").textContent = overwrites.length
    ? "写入前确认，下面有文件会被覆盖"
    : "写入前确认，下面的文件都会新建";
  const full = pending.content != null ? pending.content : (pending.preview || "");
  const chars = pending.chars != null ? pending.chars : full.length;
  const where = pending.workspace ? "工作区：" + pending.workspace + "。" : "";
  $("confirm-meta").textContent = where + "共 " + chars + " 字。下面是将要保存的全文，确认后按这份写入，不会重新生成。先不写的话，文件保持原样。";
  $("confirm-preview").textContent = full;
  const optional = files.some((file) => file.optional);
  $("docx-toggle").hidden = !optional;
  if (confirmPath !== pending.path) {
    confirmPath = pending.path || "";
    $("also-docx").checked = !!pending.also_docx;
  }
  if (!confirming) {
    $("approve").disabled = false;
    $("reject").disabled = false;
  }
}

function appendFileGroup(parent, title, files) {
  if (!files.length) return;
  const head = document.createElement("p");
  head.className = "file-group";
  head.textContent = title;
  parent.appendChild(head);
  files.forEach((file) => {
    const line = document.createElement("p");
    line.className = "path";
    line.textContent = file.optional ? file.path + "（勾选导出 Word 才写入）" : file.path;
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
    const link = document.createElement("a");
    link.href = "/api/tasks/" + task.id + "/download/" + file.name.split("/").map(encodeURIComponent).join("/");
    link.textContent = file.name;
    link.setAttribute("download", file.name.split("/").pop());
    const size = document.createElement("span");
    size.className = "muted";
    size.textContent = formatSize(file.size);
    row.append(link, size);
    box.appendChild(row);
  });
}

function paintPreview(preview) {
  const box = $("preview");
  box.replaceChildren();
  if (!preview || !preview.content) {
    const note = document.createElement("p");
    note.className = "muted";
    note.textContent = "还没有 Markdown。";
    box.appendChild(note);
    return;
  }
  const title = document.createElement("p");
  title.className = "muted";
  title.textContent = preview.name;
  box.appendChild(title);
  renderMarkdown(box, preview.content);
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

async function refreshList() {
  let tasks = [];
  try {
    const data = await getJSON("/api/tasks");
    tasks = data.tasks || [];
  } catch (err) {
    return [];
  }
  const box = $("task-list");
  box.replaceChildren();
  if (!tasks.length) {
    const note = document.createElement("p");
    note.className = "muted";
    note.textContent = "还没有任务。关掉启动窗口后，这里的记录会清空。";
    box.appendChild(note);
    return tasks;
  }
  tasks.forEach((task) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "task-btn" + (task.id === activeId ? " is-active" : "");
    const name = document.createElement("span");
    name.textContent = task.title;
    const meta = document.createElement("small");
    meta.textContent = task.created_at + " · " + listStatus(task) + " · " + task.model;
    button.append(name, meta);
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
  if (task.status === "error") return "出错";
  if (task.status === "awaiting_confirmation") return "待确认";
  return "进行中";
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

$("workspace-save").onclick = () => saveWorkspace({ path: $("workspace-path").value });
$("workspace-reset").onclick = () => saveWorkspace({ reset: true });
$("workspace-browse").onclick = browseWorkspace;
$("workspace-path").addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    saveWorkspace({ path: $("workspace-path").value });
  }
});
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
