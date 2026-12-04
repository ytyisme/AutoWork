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
      body: { mode, prompt, source: mode === "code" ? form.source.value.trim() : "" }
    });
    form.prompt.value = "";
    selected = data.job.id;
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
    stepsEl.innerHTML = `<p class="empty">选择问答或改代码后，这里显示步骤。</p>`;
    return;
  }
  stepsEl.innerHTML = stages.map((stage, index) => `<article class="step ${esc(stage.status)}">
    <p class="kicker">${index + 1} ${esc(stage.label)}</p>
    <p class="who">${esc(stage.name)}</p>
    <p class="bar"></p>
    <p>${esc(STATUS[stage.status] || stage.status)}</p>
    <p class="help">${esc(stage.reason || stage.error || "")}</p>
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
      listStamp = "";
      render();
    });
  });
}

function renderResult(view) {
  if (!view || !view.id) {
    titleEl.textContent = "给客户";
    metaEl.textContent = mode === "code" ? "开始后按规划、编码、审查往下走。" : "开始后只把回答交给客户。";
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
  const nextAction = `${view.id}:${view.status}`;
  if (nextAction !== actionStamp) {
    actionStamp = nextAction;
    const live = view.status === "running";
    actionsEl.innerHTML = live ? `<button type="button" id="stop">停止</button>` : "";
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
  preview = await api(`/api/assignment?mode=${mode}`);
}

async function refresh() {
  try {
    const data = await api("/api/jobs");
    jobs = data.jobs;
    if (selected && !jobs.some((job) => job.id === selected)) selected = "";
    if (!selected) {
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

loadPreview().then(refresh).then(schedule);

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
