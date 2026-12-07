const TOKEN = document.querySelector('meta[name="autowork-token"]').content;
const banner = document.querySelector("#banner");
const listEl = document.querySelector("#list");
const logEl = document.querySelector("#log");
const metaEl = document.querySelector("#out-meta");
const actionsEl = document.querySelector("#out-actions");
const titleEl = document.querySelector("#out-title");
const form = document.querySelector("#job");
const sourceLabel = document.querySelector("#source-label");
const providersEl = document.querySelector("#providers");
const stepsEl = document.querySelector("#steps");

const STATUS = {
  waiting: "等待", queued: "排队", running: "进行中", succeeded: "完成", failed: "失败",
  cancelled: "已停止", timed_out: "超时", approval_required: "需要你确认",
  interrupted: "已中断", unconfirmed: "还没确认停掉", skipped: "未进行", idle: "待命"
};

let mode = "qa";
let selected = "";
let jobs = [];
let preview = null;
let listStamp = "";
let actionStamp = "";
let refreshSerial = 0;
const conversation = document.querySelector("#conversation");

function jobOptions() {
  return { mode, session_id: conversation.value, strategy: document.querySelector("#strategy").value, complexity: document.querySelector("#complexity").value, provider: document.querySelector("#provider").value, source: mode === "code" ? form.source.value.trim() : "" };
}

async function loadSessions() {
  const value = conversation.value;
  const data = await api("/api/sessions");
  if (value !== conversation.value) return;
  conversation.innerHTML = '<option value="">历史 / 新会话</option>' + data.sessions.map((item) => `<option value="${esc(item.id)}">${esc(item.title)} · ${esc(item.continuity)}</option>`).join("");
  conversation.value = value;
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[ch]));
}

async function api(path, options = {}) {
  const headers = { "X-AutoWork-Token": TOKEN };
  if (options.body) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method: options.method || "GET",
    headers,
    body: options.body ? JSON.stringify(options.body) : undefined,
    credentials: "same-origin"
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "请求失败");
  return data;
}

function showError(error) {
  banner.hidden = false;
  banner.textContent = error && error.message ? error.message : "连不上本机服务";
}

function clearError() {
  banner.hidden = true;
  banner.textContent = "";
}

document.querySelectorAll("#modes button").forEach((button) => {
  button.addEventListener("click", async () => {
    mode = button.dataset.mode;
    document.querySelectorAll("#modes button").forEach((item) => {
      item.classList.toggle("active", item === button);
    });
    sourceLabel.hidden = mode !== "code";
    selected = "";
    await loadPreview();
    render();
  });
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const prompt = form.prompt.value.trim();
  if (!prompt) return;
  try {
    const data = await api("/api/jobs", {
      method: "POST",
      body: { ...jobOptions(), prompt }
    });
    form.prompt.value = "";
    selected = data.job.id;
    await loadSessions();
    conversation.value = data.job.session_id;
    clearError();
    await refresh();
  } catch (error) {
    showError(error);
  }
});

function currentView() {
  return jobs.find((job) => job.id === selected) || (!selected ? preview : null);
}

function renderProviders(view) {
  const rows = (view && view.providers) || [];
  providersEl.innerHTML = rows.map((item) => `<article class="chip ${esc(item.status)}">
    <strong>${esc(item.name)}</strong>
    <span>${esc(item.label)}</span>
  </article>`).join("") || `<p class="empty">还没有分配。</p>`;
}

function renderSteps(view) {
  const stages = (view && view.stages) || [];
  if (!stages.length) {
    stepsEl.innerHTML = `<p class="empty">${esc(view?.error || "选择问答或改代码后，这里显示步骤。")}</p>`;
    return;
  }
  stepsEl.innerHTML = stages.map((stage, index) => `<article class="step ${esc(stage.status)}">
    <p class="kicker">${index + 1} ${esc(stage.label)}</p>
    <p class="who">${esc(stage.name)}</p>
    <p class="bar"></p>
    <p>${esc(STATUS[stage.status] || stage.status)}</p>
    <p class="help">${esc(stage.wait_reason || stage.error || stage.reason || "")}</p>
    <p class="help">${esc(stage.continuity || "")}</p>
  </article>`).join("");
}

function renderList() {
  const stamp = jobs.map((job) => `${job.id}:${job.status}:${job.id === selected ? "1" : "0"}`).join("|");
  if (stamp === listStamp) return;
  listStamp = stamp;
  if (!jobs.length) {
    listEl.innerHTML = `<p class="empty">还没有记录。</p>`;
    return;
  }
  listEl.innerHTML = jobs.map((job) => `<button type="button" class="job ${job.id === selected ? "selected" : ""}" data-id="${esc(job.id)}">
    <strong>${esc(job.title)}</strong>
    <span>${job.mode === "code" ? "改代码" : "问答"} · ${esc(STATUS[job.status] || job.status)}</span>
  </button>`).join("");
  listEl.querySelectorAll("[data-id]").forEach((button) => {
    button.addEventListener("click", () => {
      selected = button.dataset.id;
      const job = jobs.find((job) => job.id === selected);
      conversation.value = job?.owner ? "" : job?.session_id || "";
      listStamp = "";
      render();
    });
  });
}

function renderResult(view) {
  if (!view || !view.id) {
    titleEl.textContent = "给客户";
    metaEl.textContent = "开始后显示实际 AI、分派原因和续接状态。";
    logEl.textContent = "还没有开始。";
    actionsEl.innerHTML = "";
    actionStamp = "";
    return;
  }
  const live = view.status === "running" || view.status === "queued";
  const done = view.status === "succeeded";
  titleEl.textContent = done ? (view.mode === "qa" ? "给客户的回答" : "给客户的结论") : `当前：${view.current_label || "准备"}`;
  metaEl.textContent = `${view.mode === "code" ? "改代码" : "问答"} · ${STATUS[view.status] || view.status}${live ? " · 正在写入" : ""}`;
  const text = (done ? view.result : view.live_text) || (live ? "正在回复…" : "这一步还没有可读文字。");
  if (logEl.textContent !== text) {
    const stick = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 48;
    logEl.textContent = text;
    if (stick) logEl.scrollTop = logEl.scrollHeight;
  }
  const nextAction = `${view.id}:${view.status}:${view.stages.map((stage) => `${stage.task_id}:${stage.status}`).join("|")}`;
  if (nextAction !== actionStamp) {
    actionStamp = nextAction;
    const live = view.status === "running";
    const transferable = live && !view.owner && view.stages.some((stage) => stage.status === "queued") && !view.images?.length;
    actionsEl.innerHTML = (live ? `<button type="button" id="stop">停止</button>` : "") + (transferable ? '<button type="button" id="handoff">取消原排队步骤并交接所选 AI</button>' : "");
    document.querySelector("#handoff")?.addEventListener("click", async () => {
      try { await api("/api/jobs/handoff", { method: "POST", body: { job_id: view.id, provider: document.querySelector("#provider").value } }); await refresh(); } catch (error) { showError(error); }
    });
    const stop = document.querySelector("#stop");
    if (stop) {
      stop.addEventListener("click", async () => {
        await api(`/api/jobs/${view.id}/cancel`, { method: "POST", body: {} });
        await refresh();
      });
    }
  }
}

function render() {
  const view = currentView();
  renderProviders(view);
  renderSteps(view);
  renderList();
  renderResult(view);
}

async function loadPreview() {
  try { preview = await api("/api/assignment", { method: "POST", body: jobOptions() }); }
  catch (error) { preview = { stages: [], providers: [], error: error.message }; }
}

async function refresh() {
  const serial = ++refreshSerial;
  const previousSelection = selected;
  const previousSession = conversation.value;
  try {
    const data = await api("/api/jobs");
    if (serial !== refreshSerial || previousSession !== conversation.value) return;
    jobs = data.jobs;
    if (selected === previousSelection && selected && !jobs.some((job) => job.id === selected)) selected = "";
    if (!selected && !conversation.value) {
      const active = jobs.find((job) => job.status === "running" || job.status === "queued");
      if (active) selected = active.id;
    }
    if (!preview) await loadPreview();
    render();
    clearError();
  } catch (error) {
    showError(error);
  }
}

function schedule() {
  const active = jobs.some((job) => job.status === "running" || job.status === "queued");
  window.setTimeout(async () => {
    await refresh();
    schedule();
  }, active ? 400 : 1500);
}

loadSessions().then(loadPreview).then(refresh).then(schedule).catch(showError);

["strategy", "complexity", "provider", "conversation"].forEach((id) => document.querySelector(`#${id}`).addEventListener("change", async () => {
  if (id !== "provider") selected = "";
  try { await loadPreview(); render(); } catch (error) { showError(error); }
}));
document.querySelector("#new-session").addEventListener("click", async () => {
  try {
    const data = await api("/api/sessions", { method: "POST", body: { project: mode === "code" ? form.source.value.trim() : "" } });
    await loadSessions(); conversation.value = data.session.id; selected = ""; await loadPreview(); render();
  } catch (error) { showError(error); }
});
document.querySelector("#clear-memory").addEventListener("click", async () => {
  try { await api("/api/sessions/clear", { method: "POST", body: { session_id: conversation.value } }); await loadSessions(); } catch (error) { showError(error); }
});
async function memoryLoad() {
  const data = await api(`/api/memory?owner=${encodeURIComponent(document.querySelector("#memory-owner").value)}`);
  const target = document.querySelector("#memories");
  target.innerHTML = data.memories.map((item, i) => `<button type="button" data-index="${i}">${esc(item.scope)} · ${esc(item.identity || "用户")}</button>`).join("");
  target.querySelectorAll("button").forEach((button) => button.addEventListener("click", () => {
    const item = data.memories[Number(button.dataset.index)];
    document.querySelector("#memory-scope").value = item.scope; document.querySelector("#memory-id").value = item.identity; document.querySelector("#memory-text").value = item.text;
  }));
}
document.querySelector("#memory-load").addEventListener("click", () => memoryLoad().catch(showError));
for (const action of ["save", "delete"]) document.querySelector(`#memory-${action}`).addEventListener("click", async () => {
  try { await api("/api/memory", { method: "POST", body: { owner: document.querySelector("#memory-owner").value, scope: document.querySelector("#memory-scope").value, identity: document.querySelector("#memory-id").value, text: action === "delete" ? "" : document.querySelector("#memory-text").value } }); await memoryLoad(); } catch (error) { showError(error); }
});
document.querySelector("#local-run").addEventListener("click", async () => {
  try { const result = await api("/api/local", { method: "POST", body: { project: document.querySelector("#local-project").value, operation: document.querySelector("#local-operation").value } }); document.querySelector("#local-result").textContent = `退出码 ${result.exit_code} · AI 调用 ${result.ai_calls}\n${result.output}`; } catch (error) { showError(error); }
});
async function usage() {
  try {
    const data = await api("/api/overview");
    const stats = data.local_estimate;
    document.querySelector("#usage").textContent = `${data.quotas.map((item) => `${item.provider}: ${item.remaining_percent == null ? "额度未知" : item.remaining_percent + "%"} · ${item.busy ? "忙" : "闲"}`).join("\n")}\n运行 ${data.counts.running} · 排队 ${data.counts.queued}\n实际启动 ${stats.task_count} · 续接 ${stats.resume_count} · 输入字符 ${stats.input_chars} · 输出字符 ${stats.output_chars}\n续接时摘要字符 ${stats.reused_chars}（不是缓存 token）\n实测用量 ${JSON.stringify(stats.measured_usage)}\n估算 token ${stats.rough_tokens}（字符粗算，不是计费）`;
  } catch (error) { showError(error); }
  window.setTimeout(usage, 5000);
}
usage();

document.querySelector("#rihui-save").addEventListener("click", async () => {
  try {
    await api("/api/rihui/users", {
      method: "POST",
      body: {
        username: document.querySelector("#rihui-user").value.trim(),
        name: document.querySelector("#rihui-name").value.trim(),
        password: document.querySelector("#rihui-pass").value
      }
    });
    document.querySelector("#rihui-pass").value = "";
    clearError();
    banner.hidden = false;
    banner.textContent = "已写入 config/rihui.users.json";
  } catch (error) {
    showError(error);
  }
});
