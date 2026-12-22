const state = {
  token: localStorage.getItem("xeno_token") || "",
  user: null,
  models: {},
  defaults: {},
  view: "chat",
  conversationId: null,
  messages: [],
  attach: null,
  gpu: null,
  polling: {},
};

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
};

function toast(message, isError = false) {
  const t = $("toast");
  t.textContent = message;
  t.className = "toast" + (isError ? " error" : "");
  t.hidden = false;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => { t.hidden = true; }, 4000);
}

/* Media (<img>/<video>) cannot send the Authorization header, so protected
   files are fetched with the token and shown through blob: URLs. One fetch per
   file; the cache is dropped on logout. */
const mediaCache = new Map();

function setMediaSrc(node, url) {
  const key = url.split("?")[0];
  if (!mediaCache.has(key)) {
    const pending = fetch(key, { headers: { Authorization: `Bearer ${state.token}` } })
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.blob();
      })
      .then((blob) => URL.createObjectURL(blob));
    mediaCache.set(key, pending);
  }
  mediaCache.get(key)
    .then((objectUrl) => { node.src = objectUrl; })
    .catch((err) => {
      mediaCache.delete(key);
      node.classList.add("media-error");
      node.title = `Could not load media (${err.message})`;
    });
}

function clearMediaCache() {
  mediaCache.forEach((p) => p.then((u) => URL.revokeObjectURL(u)).catch(() => {}));
  mediaCache.clear();
}

async function api(path, options = {}) {
  const headers = Object.assign({}, options.headers || {});
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  let body = options.body;
  if (body && !(body instanceof FormData) && typeof body !== "string") {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const res = await fetch(path, { ...options, headers, body });
  if (res.status === 401) {
    logout(false);
    throw new Error("Please sign in again");
  }
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch (_) { data = text; }
  if (!res.ok) {
    let msg = (data && data.detail) || res.statusText || "Request failed";
    if (msg && typeof msg === "object") msg = msg.message || JSON.stringify(msg);
    const err = new Error(msg);
    err.status = res.status;
    throw err;
  }
  return data;
}

/* ---------------- Auth ---------------- */
let authMode = "login";
document.querySelectorAll("[data-auth-tab]").forEach((btn) => {
  btn.addEventListener("click", () => {
    authMode = btn.dataset.authTab;
    document.querySelectorAll("[data-auth-tab]").forEach((b) => b.classList.toggle("active", b === btn));
    $("name-field").hidden = authMode !== "register";
    $("auth-submit").textContent = authMode === "register" ? "Create account" : "Sign in";
    $("auth-error").hidden = true;
  });
});

$("auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("auth-error").hidden = true;
  const payload = { email: $("auth-email").value.trim(), password: $("auth-password").value };
  try {
    let res;
    if (authMode === "register") {
      payload.display_name = $("auth-name").value.trim();
      res = await api("/api/auth/register", { method: "POST", body: payload });
    } else {
      res = await api("/api/auth/login", { method: "POST", body: payload });
    }
    state.token = res.access_token;
    state.user = res.user;
    localStorage.setItem("xeno_token", state.token);
    await enterApp();
  } catch (err) {
    $("auth-error").textContent = err.message;
    $("auth-error").hidden = false;
  }
});

function logout(showAuth = true) {
  state.token = "";
  state.user = null;
  localStorage.removeItem("xeno_token");
  clearMediaCache();
  Object.values(state.polling).forEach((id) => clearInterval(id));
  state.polling = {};
  if (showAuth) {
    $("app-view").hidden = true;
    $("auth-view").hidden = false;
  }
}
$("logout-btn").addEventListener("click", () => logout());

/* ---------------- Navigation ---------------- */
document.querySelectorAll(".nav-item").forEach((btn) => {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
});

function switchView(view) {
  state.view = view;
  localStorage.setItem("xeno_view", view);
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${view}`));
  const titles = { chat: "Chat", images: "Images", videos: "Videos", documents: "Documents", memory: "Memory", system: "System" };
  $("view-title").textContent = titles[view] || view;
  $("model-select").hidden = view !== "chat";
  $("sidebar").classList.remove("open");
  if (view === "chat") updateModelSelect();
  if (view === "images") { loadGallery("image"); updateGalleryDefaults("image"); resumeActiveJobs("image"); }
  if (view === "videos") { loadGallery("video"); updateGalleryDefaults("video"); resumeActiveJobs("video"); }
  if (view === "documents") loadDocuments();
  if (view === "memory") loadMemories();
  if (view === "system") loadSystem();
}
$("menu-toggle").addEventListener("click", () => $("sidebar").classList.toggle("open"));

/* ---------------- Models ---------------- */
async function loadModels() {
  const data = await api("/api/models");
  state.models = data.models || {};
  state.defaults = data.defaults || {};
  populateSelect($("image-model"), state.models.image || []);
  populateSelect($("video-model"), state.models.video || []);
  updateModelSelect();
  updateGalleryDefaults("image");
  updateGalleryDefaults("video");
}

function populateSelect(select, models, includeDefault = true) {
  select.innerHTML = "";
  models.forEach((m) => {
    const opt = el("option", null, `${m.name}${m.installed === false ? " (not pulled)" : ""}`);
    opt.value = m.id;
    if (m.default && includeDefault) opt.selected = true;
    select.appendChild(opt);
  });
}

function updateModelSelect() {
  const select = $("model-select");
  const current = select.value || state.conversationModel || null;
  const list = state.attach ? (state.models.vision || []) : (state.models.chat || []);
  select.innerHTML = "";
  list.forEach((m) => {
    const opt = el("option", null, `${m.name}${m.installed === false ? " (not pulled)" : ""}`);
    opt.value = m.id;
    select.appendChild(opt);
  });
  if (current && list.some((m) => m.id === current)) select.value = current;
  else if (state.defaults[state.attach ? "vision" : "chat"]) select.value = state.defaults[state.attach ? "vision" : "chat"];
  updateThinkToggle();
  warmSelectedModel();
}

/* Preload the picked model onto the GPU while the user is still typing, so
   the first reply does not wait for a model load. Fire-and-forget. */
let warmTimer = null;
let lastWarmed = null;
function warmSelectedModel() {
  const modelId = $("model-select").value;
  // In an open conversation also rebuild its prompt cache (see /api/chat/prime).
  const key = `${modelId}|${state.attach ? "" : state.conversationId || ""}`;
  if (!modelId || !state.token || key === lastWarmed) return;
  clearTimeout(warmTimer);
  warmTimer = setTimeout(() => {
    lastWarmed = key;
    const req = state.conversationId && !state.attach
      ? api("/api/chat/prime", { method: "POST", body: { conversation_id: state.conversationId, model_id: modelId } })
      : api("/api/models/warm", { method: "POST", body: { model_id: modelId } });
    req.catch(() => { lastWarmed = null; });
  }, 400);
}

/* Thinking: "optional" models get a user toggle (off = fast replies),
   "always" models (e.g. DeepSeek-R1) always reason, "none" hides it. */
function selectedModelSpec() {
  const list = state.attach ? (state.models.vision || []) : (state.models.chat || []);
  return list.find((m) => m.id === $("model-select").value) || null;
}

function updateThinkToggle() {
  const spec = selectedModelSpec();
  const mode = (spec && spec.thinking) || "none";
  const label = $("think-label");
  const box = $("think-toggle");
  label.hidden = mode === "none" || Boolean(state.attach);
  box.disabled = mode === "always";
  if (mode === "always") box.checked = true;
  else if (box.disabled === false && box.dataset.userSet !== "1") box.checked = false;
  $("think-text").textContent = mode === "always" ? "Thinks (always)" : "Think";
}
$("model-select").addEventListener("change", () => { updateThinkToggle(); warmSelectedModel(); });
$("think-toggle").addEventListener("change", (e) => { e.target.dataset.userSet = "1"; });

function thinkingNode(text, summaryText, open) {
  const details = el("details", "thinking");
  details.open = open;
  details.appendChild(el("summary", null, summaryText));
  details.appendChild(el("div", "thinking-text", text));
  return details;
}

function updateGalleryDefaults(kind) {
  const specs = state.models[kind] || [];
  const select = kind === "image" ? $("image-model") : $("video-model");
  const spec = specs.find((m) => m.id === select.value) || specs.find((m) => m.default) || specs[0];
  if (!spec || !spec.defaults) return;
  if (kind === "image") {
    if (spec.defaults.width) $("image-width").value = spec.defaults.width;
    if (spec.defaults.height) $("image-height").value = spec.defaults.height;
    if (spec.defaults.steps) $("image-steps").value = spec.defaults.steps;
  } else {
    if (spec.defaults.width) $("video-width").value = spec.defaults.width;
    if (spec.defaults.height) $("video-height").value = spec.defaults.height;
    if (spec.defaults.length) $("video-length").value = spec.defaults.length;
    if (spec.defaults.fps) $("video-fps").value = spec.defaults.fps;
  }
}
$("image-model").addEventListener("change", () => updateGalleryDefaults("image"));
$("video-model").addEventListener("change", () => updateGalleryDefaults("video"));

/* ---------------- GPU status ---------------- */
function formatElapsed(isoStart) {
  if (!isoStart) return "";
  const secs = Math.max(0, Math.round((Date.now() - new Date(isoStart).getTime()) / 1000));
  if (!Number.isFinite(secs)) return "";
  const m = Math.floor(secs / 60), sRem = secs % 60;
  return m ? `${m}m ${sRem}s` : `${sRem}s`;
}

async function refreshGpu() {
  try {
    const status = await api("/api/system/gpu");
    state.gpu = status;
    const pill = $("gpu-pill");
    const banner = $("gpu-banner");
    pill.onclick = null;
    pill.style.cursor = "";
    if (status.locked) {
      pill.className = "gpu-pill busy";
      if (status.kind === "image" || status.kind === "video") {
        pill.style.cursor = "pointer";
        pill.title = "Show the running job";
        pill.onclick = () => switchView(`${status.kind}s`);
      }
      const elapsed = formatElapsed(status.acquired_at);
      pill.textContent = `GPU: ${status.label || status.kind || "busy"}${elapsed ? ` · ${elapsed}` : ""}`;
      $("gpu-banner-text").textContent = `GPU is busy with ${status.label || status.kind}${elapsed ? ` (running ${elapsed})` : ""}. Wait for it to finish before sending another task.`;
      banner.hidden = false;
    } else {
      pill.className = "gpu-pill idle";
      const gpu = status.gpu || {};
      pill.textContent = gpu.available && gpu.used_vram_mb !== undefined
        ? `GPU idle · ${Math.round(gpu.used_vram_mb / 1024 * 10) / 10}/${Math.round(gpu.total_vram_mb / 1024)} GB`
        : "GPU idle";
      banner.hidden = true;
    }
    if (state.view === "system") renderGpuDetails(status);
  } catch (_) { /* ignore transient status errors */ }
}

/* ---------------- Conversations ---------------- */
async function loadConversations() {
  const convs = await api("/api/conversations");
  const list = $("conversation-list");
  list.innerHTML = "";
  convs.forEach((c) => {
    const item = el("button", "conv-item" + (c.id === state.conversationId ? " active" : ""));
    item.appendChild(el("span", null, c.title || "New chat"));
    const del = el("span", "del", "×");
    del.title = "Delete conversation";
    del.addEventListener("click", async (e) => {
      e.stopPropagation();
      if (!confirm("Delete this conversation?")) return;
      await api(`/api/conversations/${c.id}`, { method: "DELETE" });
      if (state.conversationId === c.id) { state.conversationId = null; state.messages = []; renderMessages(); }
      loadConversations();
    });
    item.appendChild(del);
    item.addEventListener("click", () => openConversation(c.id));
    list.appendChild(item);
  });
}

async function openConversation(id) {
  const data = await api(`/api/conversations/${id}`);
  state.conversationId = id;
  state.conversationModel = data.model_id;
  state.messages = data.messages || [];
  $("agent-toggle").checked = false;
  renderMessages();
  updateModelSelect();
  loadConversations();
}

$("new-chat-btn").addEventListener("click", () => {
  state.conversationId = null;
  state.messages = [];
  state.attach = null;
  updateAttachPreview();
  renderMessages();
  loadConversations();
  switchView("chat");
});

/* ---------------- Chat rendering ---------------- */
function renderMessages() {
  const container = $("messages");
  container.innerHTML = "";
  if (!state.messages.length) {
    container.appendChild($("chat-empty"));
    $("chat-empty").hidden = false;
    return;
  }
  state.messages.forEach((m) => container.appendChild(renderMessage(m)));
  container.scrollTop = container.scrollHeight;
}

function artifactNode(art) {
  const wrap = el("div", "artifacts");
  const url = `/api/files/${art.output_key}`;
  if (art.kind === "video") {
    const video = el("video", "gen-media");
    setMediaSrc(video, url); video.controls = true; video.preload = "metadata";
    wrap.appendChild(video);
  } else {
    const img = el("img", "gen-media");
    setMediaSrc(img, url); img.alt = art.prompt || "Generated image";
    wrap.appendChild(img);
  }
  return wrap;
}

/* Token accounting for one reply: prompt tokens (and how many came from the
   prompt cache), generated tokens and speed. Hover for the full breakdown. */
function usageNode(u) {
  const n = (v) => Number(v || 0).toLocaleString();
  const parts = [];
  if (u.prompt_tokens) {
    const pct = Math.round((100 * (u.cache_read_tokens || 0)) / u.prompt_tokens);
    parts.push(`${n(u.prompt_tokens)} in${u.cache_read_tokens ? ` (${pct}% cached)` : ""}`);
  }
  if (u.output_tokens) parts.push(`${n(u.output_tokens)} out`);
  if (u.ttft_ms != null) parts.push(`first token ${(u.ttft_ms / 1000).toFixed(1)}s`);
  if (u.decode_tps) parts.push(`${Math.round(u.decode_tps)} tok/s`);
  const node = el("div", "usage", parts.join(" · "));
  node.title = [
    `Prompt: ${n(u.prompt_tokens)} tokens (${n(u.input_tokens)} processed, ${n(u.cache_read_tokens)} from cache)`,
    `Output: ${n(u.output_tokens)} tokens`,
    u.context_window ? `Context window: ${n(u.context_window)} tokens` : "",
    u.history_dropped ? `Oldest ${u.history_dropped} messages left out to fit the context` : "",
    u.load_ms ? `Model load: ${(u.load_ms / 1000).toFixed(1)}s` : "",
    u.prefill_ms != null ? `Prompt processing: ${n(u.prefill_ms)} ms${u.prefill_tps ? ` (${Math.round(u.prefill_tps)} tok/s)` : ""}` : "",
    u.decode_ms != null ? `Generation: ${n(u.decode_ms)} ms` : "",
  ].filter(Boolean).join("\n");
  return node;
}

function renderMessage(m) {
  const row = el("div", `msg ${m.role}`);
  const bubble = el("div", "bubble");
  bubble.appendChild(el("div", "role", m.role === "user" ? "You" : (m.model_id || "Xeno")));
  const meta = m.meta || {};
  if (m.role === "user" && meta.image_key) {
    const img = el("img", "attached");
    setMediaSrc(img, `/api/files/${meta.image_key}`); img.alt = "Attachment";
    bubble.appendChild(img);
  }
  if (meta.thinking) bubble.appendChild(thinkingNode(meta.thinking, "Thought process", false));
  const content = el("div", "msg-content", m.content || "");
  bubble.appendChild(content);
  (meta.artifacts || []).forEach((art) => bubble.appendChild(artifactNode(art)));
  if (meta.citations && meta.citations.length) {
    const rowC = el("div", "citations");
    meta.citations.forEach((c, i) => {
      const chip = el("span", "citation", `[${i + 1}] ${c.title}${c.page ? ` p.${c.page}` : ""} · ${Math.round(c.score * 100)}%`);
      chip.title = c.content;
      rowC.appendChild(chip);
    });
    bubble.appendChild(rowC);
  }
  if (meta.usage && m.role === "assistant") bubble.appendChild(usageNode(meta.usage));
  if (meta.pending_approval) bubble.appendChild(approvalCard(meta.pending_approval, meta.run_id));
  if (meta.steps && meta.steps.length) {
    const details = el("details", "steps");
    details.appendChild(el("summary", null, `Agent trace (${meta.steps.length} steps)`));
    const pre = el("pre", null, JSON.stringify(meta.steps, null, 2));
    details.appendChild(pre);
    bubble.appendChild(details);
  }
  row.appendChild(bubble);
  return row;
}

function approvalCard(pending, runId) {
  const card = el("div", "approval-card");
  card.appendChild(el("strong", null, `Approve ${pending.tool}?`));
  card.appendChild(el("div", null, pending.reason || "This action needs your approval."));
  card.appendChild(el("pre", null, JSON.stringify(pending.arguments, null, 2)));
  const actions = el("div", "approval-actions");
  const approve = el("button", "primary", "Approve");
  const deny = el("button", "ghost", "Deny");
  const finish = async (ok) => {
    approve.disabled = true; deny.disabled = true;
    try {
      const run = await api(`/api/agent/runs/${runId}/approve`, { method: "POST", body: { approve: ok } });
      card.replaceWith(el("div", null, ok ? "Approved. Continuing..." : "Denied."));
      appendAssistantRun(run);
    } catch (err) {
      toast(err.message, true);
      approve.disabled = false; deny.disabled = false;
    }
  };
  approve.addEventListener("click", () => finish(true));
  deny.addEventListener("click", () => finish(false));
  actions.appendChild(approve); actions.appendChild(deny);
  card.appendChild(actions);
  return card;
}

function appendAssistantRun(run) {
  const msg = {
    role: "assistant",
    content: run.output || "",
    model_id: run.model_id,
    meta: {
      run_id: run.id,
      artifacts: run.artifacts || [],
      pending_approval: run.pending_approval,
      steps: run.steps || [],
    },
  };
  state.messages.push(msg);
  if (run.conversation_id) state.conversationId = run.conversation_id;
  renderMessages();
  loadConversations();
  if (state.conversationId) openConversation(state.conversationId);
}

/* ---------------- Chat sending ---------------- */
$("chat-attach-btn").addEventListener("click", () => $("chat-file").click());
$("chat-file").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  try {
    const form = new FormData();
    form.append("file", file);
    const res = await api("/api/files/upload", { method: "POST", body: form });
    state.attach = res;
    // Preview the local file; no need to download it back from the server.
    const previewUrl = URL.createObjectURL(file);
    const preview = $("attach-img");
    if (preview.dataset.objectUrl) URL.revokeObjectURL(preview.dataset.objectUrl);
    preview.dataset.objectUrl = previewUrl;
    preview.src = previewUrl;
    $("attach-name").textContent = res.filename;
    $("attach-preview").hidden = false;
    updateModelSelect();
  } catch (err) { toast(err.message, true); }
  e.target.value = "";
});
$("attach-clear").addEventListener("click", () => {
  state.attach = null;
  updateAttachPreview();
  updateModelSelect();
});
function updateAttachPreview() {
  $("attach-preview").hidden = !state.attach;
}

const chatInput = $("chat-input");
chatInput.addEventListener("input", () => {
  chatInput.style.height = "auto";
  chatInput.style.height = Math.min(160, chatInput.scrollHeight) + "px";
});
chatInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendChat();
  }
});
$("chat-send").addEventListener("click", sendChat);

function appendLocalMessage(msg) {
  state.messages.push(msg);
  if (state.messages.length === 1) { $("messages").innerHTML = ""; }
  $("messages").appendChild(renderMessage(msg));
  $("messages").scrollTop = $("messages").scrollHeight;
}

async function sendChat() {
  const text = chatInput.value.trim();
  if (!text) return;
  const sendBtn = $("chat-send");
  sendBtn.disabled = true;
  const modelId = $("model-select").value || null;
  const attach = state.attach;
  const userMeta = attach ? { image_key: attach.key } : {};
  chatInput.value = "";
  chatInput.style.height = "auto";
  state.attach = null;
  updateAttachPreview();
  appendLocalMessage({ role: "user", content: text, meta: userMeta });
  try {
    if ($("agent-toggle").checked) {
      await sendAgent(text, modelId, attach);
    } else {
      await sendStreaming(text, modelId, attach);
    }
  } finally {
    sendBtn.disabled = false;
  }
}

async function sendAgent(text, modelId, attach) {
  appendLocalMessage({ role: "assistant", content: "Thinking...", model_id: "agent" });
  const placeholder = state.messages[state.messages.length - 1];
  try {
    const run = await api("/api/agent/run", {
      method: "POST",
      body: { conversation_id: state.conversationId, message: text, model_id: modelId, image_key: attach ? attach.key : null },
    });
    placeholder.content = run.output || "";
    placeholder.model_id = run.model_id;
    placeholder.meta = { run_id: run.id, artifacts: run.artifacts || [], pending_approval: run.pending_approval, steps: run.steps || [] };
    if (run.status === "awaiting_approval") placeholder.content = run.output || "Waiting for your approval to continue.";
    if (run.conversation_id) state.conversationId = run.conversation_id;
    renderMessages();
    loadConversations();
  } catch (err) {
    placeholder.content = `Error: ${err.message}`;
    renderMessages();
    toast(err.message, true);
    refreshGpu();
  }
}

async function sendStreaming(text, modelId, attach) {
  const assistant = { role: "assistant", content: "", model_id: modelId || "", meta: {} };
  appendLocalMessage(assistant);
  const bubble = $("messages").lastChild.querySelector(".bubble");
  const contentNode = bubble.querySelector(".msg-content");
  let thinkingEl = null;
  let thinkingStarted = 0;
  const finishThinking = () => {
    if (thinkingEl && thinkingStarted) {
      const secs = Math.max(1, Math.round((Date.now() - thinkingStarted) / 1000));
      thinkingEl.querySelector("summary").textContent = `Thought for ${secs}s`;
      thinkingEl.open = false;
      thinkingStarted = 0;
    }
  };
  try {
    const res = await fetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${state.token}` },
      body: JSON.stringify({
        conversation_id: state.conversationId,
        message: text,
        model_id: modelId,
        use_documents: $("rag-toggle").checked,
        image_key: attach ? attach.key : null,
        think: !$("think-label").hidden && $("think-toggle").checked,
      }),
    });
    if (res.status === 423) {
      const data = await res.json();
      const detail = data.detail || {};
      throw new Error(detail.message || "GPU is busy");
    }
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error((data.detail && (data.detail.message || data.detail)) || "Request failed");
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buffer.indexOf("\n\n")) >= 0) {
        const raw = buffer.slice(0, idx).trim();
        buffer = buffer.slice(idx + 2);
        if (!raw.startsWith("data:")) continue;
        const event = JSON.parse(raw.slice(5).trim());
        if (event.type === "meta") {
          assistant.meta.citations = event.citations || [];
          if (event.conversation_id) state.conversationId = event.conversation_id;
        } else if (event.type === "thinking") {
          if (!thinkingEl) {
            thinkingStarted = Date.now();
            thinkingEl = thinkingNode("", "Thinking…", true);
            bubble.insertBefore(thinkingEl, contentNode);
          }
          assistant.meta.thinking = (assistant.meta.thinking || "") + (event.content || "");
          thinkingEl.querySelector(".thinking-text").textContent = assistant.meta.thinking;
          $("messages").scrollTop = $("messages").scrollHeight;
        } else if (event.type === "token") {
          if (event.content) finishThinking();
          assistant.content += event.content || "";
          contentNode.textContent = assistant.content;
          $("messages").scrollTop = $("messages").scrollHeight;
        } else if (event.type === "done") {
          assistant.model_id = event.model || assistant.model_id;
          if (event.usage) assistant.meta.usage = event.usage;
          assistant.meta.citations = event.citations || assistant.meta.citations || [];
          if (event.conversation_id) state.conversationId = event.conversation_id;
        } else if (event.type === "error") {
          assistant.content += `\n\n[Error: ${event.error}]`;
          contentNode.textContent = assistant.content;
        }
      }
    }
    renderMessages();
    loadConversations();
  } catch (err) {
    assistant.content = `Error: ${err.message}`;
    renderMessages();
    toast(err.message, true);
    refreshGpu();
  }
}

/* ---------------- Image / Video generation ---------------- */
async function uploadSourceImage(input) {
  const file = input.files[0];
  if (!file) return null;
  const form = new FormData();
  form.append("file", file);
  const res = await api("/api/files/upload", { method: "POST", body: form });
  return res.key;
}

function jobPayload(kind) {
  if (kind === "image") {
    return {
      prompt: $("image-prompt").value.trim(),
      model_id: $("image-model").value,
      width: Number($("image-width").value),
      height: Number($("image-height").value),
      steps: Number($("image-steps").value),
      seed: Number($("image-seed").value),
    };
  }
  return {
    prompt: $("video-prompt").value.trim(),
    model_id: $("video-model").value,
    width: Number($("video-width").value),
    height: Number($("video-height").value),
    length: Number($("video-length").value),
    fps: Number($("video-fps").value),
  };
}

/* Jobs are persisted server-side (status, stage, progress), so the page can
   leave, reload or come back later and pick up whatever is still running. */
const activePolls = new Set();

function mediaEls(kind) {
  return {
    errorBox: $(kind === "image" ? "image-error" : "video-error"),
    resultBox: $(kind === "image" ? "image-result" : "video-result"),
    button: $(kind === "image" ? "image-generate" : "video-generate"),
  };
}

function renderJobProgress(resultBox, job, kind) {
  resultBox.innerHTML = "";
  const wrap = el("div", "job-progress");
  const head = el("div", "job-progress-head");
  head.appendChild(el("span", "spinner"));
  const elapsed = formatElapsed(job.started_at || job.created_at);
  head.appendChild(el("span", null, `${job.status === "queued" ? "Queued" : "Generating"}${elapsed ? ` · ${elapsed}` : ""}`));
  wrap.appendChild(head);
  wrap.appendChild(el("div", "job-stage muted", job.stage || "starting"));
  const bar = el("div", "progress-bar");
  const fill = el("div", "progress-fill");
  if (typeof job.progress === "number") {
    fill.style.width = `${Math.round(job.progress * 100)}%`;
  } else {
    bar.classList.add("indeterminate");
  }
  bar.appendChild(fill);
  wrap.appendChild(bar);
  wrap.appendChild(el("div", "job-prompt muted", job.prompt));
  const cancel = el("button", "ghost small", "Cancel");
  cancel.addEventListener("click", async () => {
    cancel.disabled = true;
    try { await api(`/api/jobs/${job.id}/cancel`, { method: "POST" }); refreshGpu(); }
    catch (err) { toast(err.message, true); cancel.disabled = false; }
  });
  wrap.appendChild(cancel);
  resultBox.appendChild(wrap);
}

function renderJobResult(resultBox, job, kind) {
  resultBox.innerHTML = "";
  if (job.status === "succeeded" && job.output_url) {
    const url = `${job.output_url}?t=${job.finished_at || ""}`;
    if (kind === "video") {
      const video = el("video"); setMediaSrc(video, url); video.controls = true; video.autoplay = true;
      resultBox.appendChild(video);
    } else {
      const img = el("img"); setMediaSrc(img, url); img.alt = job.prompt;
      resultBox.appendChild(img);
    }
  } else {
    resultBox.appendChild(el("p", "error", job.error || `Job ${job.status}`));
  }
}

async function generateMedia(kind) {
  const { errorBox, resultBox, button } = mediaEls(kind);
  errorBox.hidden = true;
  const payload = jobPayload(kind);
  if (!payload.prompt) { errorBox.textContent = "Write a prompt first"; errorBox.hidden = false; return; }
  button.disabled = true;
  try {
    const imageKey = await uploadSourceImage($(kind === "image" ? "image-file" : "video-file"));
    if (imageKey) payload.image_key = imageKey;
    const job = await api(`/api/${kind}s/generate`, { method: "POST", body: payload });
    renderJobProgress(resultBox, job, kind);
    refreshGpu();
    await pollJob(job.id, kind);
  } catch (err) {
    errorBox.textContent = err.message;
    errorBox.hidden = false;
    toast(err.message, true);
    button.disabled = false;
    refreshGpu();
  }
}

async function pollJob(jobId, kind) {
  if (activePolls.has(jobId)) return;
  activePolls.add(jobId);
  const { resultBox, button } = mediaEls(kind);
  button.disabled = true;
  let failures = 0;
  try {
    // No client-side deadline: the server owns timeouts (videos can take an hour
    // or more on an 8 GB card) and every state below is persisted.
    while (state.token) {
      let job;
      try {
        job = await api(`/api/jobs/${jobId}`);
        failures = 0;
      } catch (err) {
        if (++failures >= 10) throw err; // API restarting: keep trying for a while
        await new Promise((r) => setTimeout(r, 3000));
        continue;
      }
      if (job.status === "queued" || job.status === "running") {
        if (state.view === `${kind}s`) renderJobProgress(resultBox, job, kind);
        await new Promise((r) => setTimeout(r, kind === "video" ? 2000 : 1000));
        continue;
      }
      renderJobResult(resultBox, job, kind);
      if (job.status === "succeeded") toast(`${kind === "video" ? "Video" : "Image"} ready`);
      loadGallery(kind);
      return job;
    }
  } finally {
    activePolls.delete(jobId);
    button.disabled = false;
    refreshGpu();
  }
}

async function resumeActiveJobs(kind) {
  try {
    const active = await api(`/api/jobs?kind=${kind}&status=active&limit=1`);
    if (!active.length) return;
    const job = active[0];
    renderJobProgress(mediaEls(kind).resultBox, job, kind);
    pollJob(job.id, kind);
  } catch (_) { /* ignore */ }
}

$("image-generate").addEventListener("click", () => generateMedia("image"));
$("video-generate").addEventListener("click", () => generateMedia("video"));

async function loadGallery(kind) {
  try {
    const jobs = await api(`/api/jobs?kind=${kind}&limit=24`);
    const container = $(kind === "image" ? "image-gallery" : "video-gallery");
    container.innerHTML = "";
    if (!jobs.length) { container.appendChild(el("p", "muted", "Nothing generated yet.")); return; }
    jobs.forEach((job) => {
      const card = el("div", `gallery-item status-${job.status}`);
      if (job.status === "succeeded" && job.output_url) {
        const url = `${job.output_url}?t=${job.finished_at || ""}`;
        if (kind === "video") {
          const video = el("video"); setMediaSrc(video, url); video.controls = true; video.preload = "metadata";
          card.appendChild(video);
        } else {
          const img = el("img"); setMediaSrc(img, url); img.alt = job.prompt;
          card.appendChild(img);
        }
      } else {
        const placeholder = el("div", "gallery-placeholder");
        if (job.status === "queued" || job.status === "running") {
          const pct = typeof job.progress === "number" ? ` · ${Math.round(job.progress * 100)}%` : "";
          placeholder.appendChild(el("span", "spinner"));
          placeholder.appendChild(el("span", null, ` ${job.stage || job.status}${pct}`));
        } else {
          placeholder.appendChild(el("span", "error", job.status === "cancelled" ? "Cancelled" : "Failed"));
          if (job.error) placeholder.title = job.error;
        }
        card.appendChild(placeholder);
      }
      const secs = job.duration_ms ? `${Math.round(job.duration_ms / 1000)}s` : formatElapsed(job.started_at);
      const meta = el("div", "meta", `${job.model_id}${secs ? ` · ${secs}` : ""}`);
      meta.title = job.prompt + (job.error ? `\n\n${job.error}` : "");
      card.appendChild(meta);
      container.appendChild(card);
    });
  } catch (_) { /* ignore */ }
}

/* ---------------- Documents ---------------- */
$("doc-upload-btn").addEventListener("click", async () => {
  const errorBox = $("doc-error");
  errorBox.hidden = true;
  const file = $("doc-file").files[0];
  if (!file) { errorBox.textContent = "Choose a file first"; errorBox.hidden = false; return; }
  const form = new FormData();
  form.append("file", file);
  if ($("doc-title").value.trim()) form.append("title", $("doc-title").value.trim());
  try {
    await api("/api/documents", { method: "POST", body: form });
    $("doc-file").value = "";
    $("doc-title").value = "";
    toast("Uploaded. Indexing in the background...");
    await loadDocuments();
    startDocPolling();
  } catch (err) {
    errorBox.textContent = err.message;
    errorBox.hidden = false;
  }
});

function startDocPolling() {
  if (state.polling.docs) return;
  state.polling.docs = setInterval(async () => {
    const docs = await loadDocuments();
    if (!docs.some((d) => d.status === "pending" || d.status === "processing")) {
      clearInterval(state.polling.docs);
      delete state.polling.docs;
    }
  }, 3000);
}

async function loadDocuments() {
  const docs = await api("/api/documents");
  const list = $("doc-list");
  list.innerHTML = "";
  if (!docs.length) { list.appendChild(el("p", "muted", "No documents yet.")); return docs; }
  docs.forEach((d) => {
    const item = el("div", "list-item");
    const info = el("div", "grow");
    info.appendChild(el("div", "title", d.title));
    const sub = d.error ? `${d.filename} · ${d.error}` : `${d.filename} · ${d.chunk_count} chunks${d.page_count ? ` · ${d.page_count} pages` : ""}`;
    info.appendChild(el("div", "sub", sub));
    item.appendChild(info);
    item.appendChild(el("span", `badge ${d.status}`, d.status));
    const actions = el("div", "row");
    const re = el("button", "ghost", "Re-ingest");
    re.addEventListener("click", async () => {
      try { await api(`/api/documents/${d.id}/reingest`, { method: "POST" }); await loadDocuments(); startDocPolling(); }
      catch (err) { toast(err.message, true); }
    });
    const del = el("button", "ghost", "Delete");
    del.addEventListener("click", async () => {
      if (!confirm(`Delete ${d.title}?`)) return;
      await api(`/api/documents/${d.id}`, { method: "DELETE" });
      loadDocuments();
    });
    actions.appendChild(re); actions.appendChild(del);
    item.appendChild(actions);
    list.appendChild(item);
  });
  return docs;
}

$("doc-search-btn").addEventListener("click", async () => {
  const query = $("doc-search-query").value.trim();
  if (!query) return;
  const box = $("doc-search-results");
  box.innerHTML = "";
  box.appendChild(el("p", "muted", "Searching..."));
  try {
    const data = await api("/api/documents/search", { method: "POST", body: { query, top_k: 5 } });
    box.innerHTML = "";
    if (!data.results.length) { box.appendChild(el("p", "muted", "No relevant passages found.")); return; }
    data.results.forEach((r, i) => {
      const item = el("div", "result-item");
      item.appendChild(el("div", "src", `[${i + 1}] ${r.title}${r.page ? ` · page ${r.page}` : ""} · ${Math.round(r.score * 100)}%`));
      item.appendChild(el("div", null, r.content.slice(0, 500)));
      box.appendChild(item);
    });
  } catch (err) {
    box.innerHTML = "";
    box.appendChild(el("p", "error", err.message));
  }
});

/* ---------------- Memory ---------------- */
$("memory-add-btn").addEventListener("click", async () => {
  const errorBox = $("memory-error");
  errorBox.hidden = true;
  const content = $("memory-content").value.trim();
  if (!content) return;
  try {
    await api("/api/memories", { method: "POST", body: { content, kind: $("memory-kind").value } });
    $("memory-content").value = "";
    toast("Memory saved");
    loadMemories();
  } catch (err) {
    errorBox.textContent = err.message;
    errorBox.hidden = false;
  }
});

async function loadMemories() {
  const memories = await api("/api/memories");
  const list = $("memory-list");
  list.innerHTML = "";
  if (!memories.length) { list.appendChild(el("p", "muted", "No memories yet. Xeno can also save them through the agent's remember tool.")); return; }
  memories.forEach((m) => {
    const item = el("div", "list-item");
    const info = el("div", "grow");
    info.appendChild(el("div", null, m.content));
    info.appendChild(el("div", "sub", `${m.kind} · ${m.source} · ${new Date(m.created_at).toLocaleString()}`));
    item.appendChild(info);
    const del = el("button", "ghost", "Delete");
    del.addEventListener("click", async () => {
      await api(`/api/memories/${m.id}`, { method: "DELETE" });
      loadMemories();
    });
    item.appendChild(del);
    list.appendChild(item);
  });
}

$("memory-search-btn").addEventListener("click", async () => {
  const query = $("memory-search-query").value.trim();
  if (!query) return;
  const box = $("memory-search-results");
  box.innerHTML = "";
  box.appendChild(el("p", "muted", "Searching..."));
  try {
    const data = await api("/api/memories/search", { method: "POST", body: { query, top_k: 5 } });
    box.innerHTML = "";
    if (!data.results.length) { box.appendChild(el("p", "muted", "Nothing relevant found.")); return; }
    data.results.forEach((r) => {
      const item = el("div", "result-item");
      item.appendChild(el("div", "src", `${r.kind} · ${Math.round(r.score * 100)}%`));
      item.appendChild(el("div", null, r.content));
      box.appendChild(item);
    });
  } catch (err) {
    box.innerHTML = "";
    box.appendChild(el("p", "error", err.message));
  }
});

/* ---------------- System ---------------- */
async function loadSystem() {
  try {
    const data = await api("/api/system/status");
    const grid = $("service-status");
    grid.innerHTML = "";
    Object.entries(data.services).forEach(([name, ok]) => {
      const card = el("div", "status-card");
      card.appendChild(el("div", "name", name));
      card.appendChild(el("div", `state ${ok ? "ok" : "bad"}`, ok ? "Online" : "Offline"));
      grid.appendChild(card);
    });
    renderGpuDetails(data.gpu);
  } catch (err) { toast(err.message, true); }
}

function renderGpuDetails(status) {
  const box = $("gpu-details");
  if (!box) return;
  box.innerHTML = "";
  const gpu = status.gpu || {};
  const rows = [
    ["Lock", status.locked ? `Busy: ${status.label || status.kind}` : "Free"],
    ["Task ID", status.task_id || "—"],
    ["Acquired", status.acquired_at || "—"],
    ["Tasks completed", String(status.tasks_completed ?? 0)],
    ["Total GPU seconds", String(status.total_gpu_seconds ?? 0)],
    ["GPU", gpu.available ? `${gpu.name} · ${gpu.used_vram_mb}/${gpu.total_vram_mb} MB · ${gpu.utilization_pct}% util · ${gpu.temperature_c ?? "?"}°C` : `Unavailable (${gpu.reason || "no NVML"})`],
    ["RAM", gpu.ram_total_mb ? `${gpu.ram_used_mb}/${gpu.ram_total_mb} MB` : "—"],
  ];
  rows.forEach(([k, v]) => {
    const row = el("div", "row2");
    row.appendChild(el("span", "muted", k));
    row.appendChild(el("span", null, v));
    box.appendChild(row);
  });
}
$("system-refresh").addEventListener("click", loadSystem);

/* ---------------- Boot ---------------- */
async function enterApp() {
  $("auth-view").hidden = true;
  $("app-view").hidden = false;
  $("user-email").textContent = state.user ? state.user.email : "";
  await loadModels();
  await loadConversations();
  await refreshGpu();
  setInterval(refreshGpu, 4000);
  const saved = localStorage.getItem("xeno_view");
  switchView(document.getElementById(`view-${saved}`) ? saved : "chat");
}

(async function init() {
  if (!state.token) return;
  try {
    state.user = await api("/api/auth/me");
    await enterApp();
  } catch (_) {
    logout();
  }
})();
