const loginBox = document.querySelector("#login");
const chatBox = document.querySelector("#chat");
const threadEl = document.querySelector("#thread");
const banner = document.querySelector("#banner");
const logoutBtn = document.querySelector("#logout");
const picks = document.querySelector("#picks");
const imageInput = document.querySelector("#images");
let pictures = [];
const STATUS = { queued: "排队", running: "正在回复", succeeded: "完成", failed: "失败", cancelled: "已停止", timed_out: "超时" };

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[ch]));
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    method: options.method || "GET",
    headers: options.body ? { "Content-Type": "application/json" } : {},
    body: options.body ? JSON.stringify(options.body) : undefined,
    credentials: "same-origin"
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "请求失败");
  return data;
}

function showError(error) {
  banner.hidden = false;
  banner.textContent = error && error.message ? error.message : "连不上服务";
}

function clearError() {
  banner.hidden = true;
}

function authFailed(error) {
  return Boolean(error && error.message === "请先登录");
}

function showLogin() {
  loginBox.hidden = false;
  chatBox.hidden = true;
  logoutBtn.hidden = true;
}

function showChat() {
  loginBox.hidden = true;
  chatBox.hidden = false;
  logoutBtn.hidden = false;
}

function bubble(kind, who, text, extra) {
  const label = who ? `<span class="who">${esc(who)}</span>` : "";
  return `<article class="bubble ${kind}">${label}${esc(text)}${extra || ""}</article>`;
}

function videoTags(job) {
  return (job.videos || []).map((name) => `<video controls playsinline preload="metadata" src="/api/agent/media?job=${encodeURIComponent(job.id)}&name=${encodeURIComponent(name)}"></video>`).join("");
}

let drawn = "";

function render(jobs) {
  if (!jobs.length) {
    if (drawn) {
      drawn = "";
      threadEl.innerHTML = "";
    }
    return;
  }
  const html = [];
  jobs.forEach((job) => {
    const note = (job.images || []).length ? `\n${job.images.length} 张图片` : "";
    html.push(bubble("customer", "", `${job.prompt || job.title}${note}`));
    (job.stages || []).forEach((stage) => {
      const live = stage.status === "running" || stage.status === "queued";
      const hasVideo = (job.videos || []).length > 0;
      const waiting = job.mode === "video" ? "正在生成视频…" : "正在回复…";
      const text = hasVideo ? "" : (stage.text || (live ? waiting : (stage.error || "还没有回复")));
      html.push(bubble("cli", STATUS[stage.status] || stage.status, text, videoTags(job)));
    });
  });
  const next = html.join("");
  if (next === drawn) return;
  const playing = [...threadEl.querySelectorAll("video")].map((node) => ({
    src: node.getAttribute("src"),
    time: node.currentTime || 0,
    paused: node.paused
  }));
  const stick = threadEl.scrollHeight - threadEl.scrollTop - threadEl.clientHeight < 48;
  drawn = next;
  threadEl.innerHTML = next;
  threadEl.querySelectorAll("video").forEach((node) => {
    const prev = playing.find((item) => item.src === node.getAttribute("src"));
    if (!prev || !prev.time) return;
    node.addEventListener("loadedmetadata", () => {
      node.currentTime = prev.time;
      if (!prev.paused) node.play().catch(() => {});
    }, { once: true });
  });
  if (stick) threadEl.scrollTop = threadEl.scrollHeight;
}

async function refresh() {
  const data = await api("/api/agent/thread");
  render(data.jobs || []);
  return data.jobs || [];
}

document.querySelector("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  try {
    await api("/api/agent/login", {
      method: "POST",
      body: { username: form.username.value.trim(), password: form.password.value }
    });
    form.password.value = "";
    clearError();
    showChat();
    await refresh();
  } catch (error) {
    showError(error);
  }
});

function drawPicks() {
  picks.innerHTML = pictures.map((item, index) => `<span class="pick"><img alt="" src="${item.url}"><button type="button" data-index="${index}" aria-label="移除">×</button></span>`).join("");
}

document.querySelector("#add-image").addEventListener("click", () => imageInput.click());
imageInput.addEventListener("change", () => {
  const added = Array.from(imageInput.files || []).map((file) => ({ file, url: URL.createObjectURL(file) }));
  const next = pictures.concat(added);
  next.slice(8).forEach((item) => URL.revokeObjectURL(item.url));
  pictures = next.slice(0, 8);
  imageInput.value = "";
  drawPicks();
});
picks.addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  const removed = pictures.splice(Number(button.dataset.index), 1)[0];
  if (removed) URL.revokeObjectURL(removed.url);
  drawPicks();
});

function fileData(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || "").split(",")[1] || "");
    reader.onerror = () => reject(new Error("图片读取失败"));
    reader.readAsDataURL(file);
  });
}

document.querySelector("#ask").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const prompt = form.prompt.value.trim();
  if (!prompt) return;
  try {
    const images = [];
    for (const item of pictures) images.push({ data: await fileData(item.file) });
    await api("/api/agent/ask", { method: "POST", body: { prompt, images } });
    form.prompt.value = "";
    pictures.forEach((item) => URL.revokeObjectURL(item.url));
    pictures = [];
    drawPicks();
    clearError();
    await refresh();
  } catch (error) {
    showError(error);
    if (authFailed(error)) showLogin();
  }
});

logoutBtn.addEventListener("click", async () => {
  await api("/api/agent/logout", { method: "POST", body: {} });
  showLogin();
});

async function boot() {
  try {
    await api("/api/agent/session");
    showChat();
    await refresh();
  } catch (error) {
    showLogin();
  }
}

boot();
window.setInterval(async () => {
  if (chatBox.hidden) return;
  try { await refresh(); } catch (error) { if (authFailed(error)) showLogin(); }
}, 400);
