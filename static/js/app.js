const $ = (selector, root = document) => root.querySelector(selector);
const sourceList = $("#library-list");
const selectedSources = new Set();
const viewTitles = {
  dashboard: ["Dashboard", "Your personal research workspace"],
  chat: ["AI Research Chat", "Ask questions grounded in your sources"],
  library: ["Document Library", "Manage your research sources"],
  history: ["Research History", "Pick up where you left off"],
  settings: ["Settings", "Personalize your workspace"],
  about: ["About ResearchAI", "Intelligent RAG-Based Research Assistant"],
};
let activeSession = null;
let toastTimer;
let allSources = [];
let uploadInProgress = false;
let csrfToken = "";
let currentUser = null;
let authMode = "login";
let pendingAttachments = [];
let currentAttachments = [];

function notify(message, error = false) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.className = `toast show${error ? " error" : ""}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.className = "toast"; }, 3500);
}

async function api(path, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (!["GET", "HEAD", "OPTIONS"].includes(method) && csrfToken) {
    headers["X-CSRF-Token"] = csrfToken;
  }
  const response = await fetch(path, {
    ...options,
    headers,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

function updateAuthMode() {
  const creating = authMode === "register";
  $("#auth-heading").textContent = creating ? "Create your account" : "Welcome back";
  $("#auth-copy").textContent = creating
    ? "Create a private workspace with your username, email, and password."
    : "Sign in to continue to your research.";
  $("#auth-email-field").hidden = !creating;
  $("#auth-email").required = creating;
  $("#auth-email").autocomplete = creating ? "email" : "off";
  $("#auth-submit").textContent = creating ? "Create account" : "Sign in";
  $("#auth-switch-copy").textContent = creating ? "Already have an account?" : "New to ResearchAI?";
  $("#auth-toggle").textContent = creating ? "Sign in" : "Create an account";
  $("#auth-password").autocomplete = creating ? "new-password" : "current-password";
  $("#auth-password").minLength = creating ? 12 : 0;
  $("#auth-error").textContent = "";
}

async function showWorkspace(user) {
  clearUserWorkspaceState();
  currentUser = user;
  $("#user-name").textContent = user.username;
  $("#auth-screen").hidden = true;
  $("#app-shell").hidden = false;
  try {
    await Promise.all([
      loadSources(), loadSessions(), loadDashboard(), loadHealth(), resumeActiveDocumentJob(),
    ]);
  } catch (error) {
    notify(error.message, true);
  }
}

function clearUserWorkspaceState() {
  activeSession = null;
  allSources = [];
  selectedSources.clear();
  pendingAttachments = [];
  currentAttachments = [];
  $("#messages").replaceChildren();
  $("#chat-empty").classList.remove("hidden");
  $("#question-input").value = "";
  $("#attachment-status").textContent = "";
  $("#attachment-status").classList.remove("progress-error");
  $("#session-list").replaceChildren();
  $("#history-list").replaceChildren();
  $("#library-list").replaceChildren();
  $("#dashboard-activity").replaceChildren();
  $("#user-name").textContent = "";
  $("#stat-documents").textContent = "—";
  $("#stat-processed").textContent = "—";
  $("#stat-questions").textContent = "—";
  $("#context-source-count").textContent = "0 sources";
  renderAttachmentList();
  renderEvidence([]);
}

async function initializeAuthentication() {
  try {
    const response = await fetch("/api/auth/me");
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Could not load the sign-in page.");
    csrfToken = data.csrf_token;
    if (data.user) await showWorkspace(data.user);
    else $("#auth-screen").hidden = false;
  } catch (error) {
    $("#auth-error").textContent = error.message;
    $("#auth-screen").hidden = false;
  }
}

$("#auth-toggle").addEventListener("click", () => {
  authMode = authMode === "login" ? "register" : "login";
  updateAuthMode();
});
$("#auth-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = $("#auth-submit");
  submit.disabled = true;
  $("#auth-error").textContent = "";
  try {
    const endpoint = authMode === "register" ? "/api/auth/register" : "/api/auth/login";
    const credentials = {
      username: $("#auth-username").value,
      password: $("#auth-password").value,
    };
    if (authMode === "register") credentials.email = $("#auth-email").value;
    const result = await api(endpoint, {
      method: "POST",
      body: JSON.stringify(credentials),
    });
    csrfToken = result.csrf_token;
    $("#auth-password").value = "";
    $("#auth-email").value = "";
    await showWorkspace(result.user);
  } catch (error) {
    $("#auth-error").textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});
$("#logout-button").addEventListener("click", async () => {
  try {
    const result = await api("/api/auth/logout", { method: "POST", body: "{}" });
    csrfToken = result.csrf_token;
    currentUser = null;
    clearUserWorkspaceState();
    $("#app-shell").hidden = true;
    $("#auth-screen").hidden = false;
    $("#auth-username").value = "";
    $("#auth-password").value = "";
    $("#auth-email").value = "";
    renderAttachmentList();
    updateAuthMode();
  } catch (error) {
    notify(error.message, true);
  }
});

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
}

function safeMessageMarkup(text) {
  const codeBlocks = [];
  let safe = escapeHtml(text).replace(/```([^\n]*)\n?([\s\S]*?)```/g, (_match, language, code) => {
    const label = language.trim() ? `<span class="code-language">${escapeHtml(language.trim())}</span>` : "";
    codeBlocks.push(`<pre>${label}<code>${code}</code></pre>`);
    return `\u0000CODE${codeBlocks.length - 1}\u0000`;
  });
  safe = safe.replace(/`([^`\n]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
    .replace(/^### (.+)$/gm, "<h3>$1</h3>")
    .replace(/\[(S\d+)\]/g, '<span class="citation-tag">[$1]</span>')
    .replace(/\n/g, "<br>");
  return safe.replace(/\u0000CODE(\d+)\u0000/g, (_match, index) => codeBlocks[Number(index)]);
}

function navigate(view) {
  if (!viewTitles[view]) return;
  document.querySelectorAll(".view").forEach((section) => section.classList.toggle("active", section.id === `view-${view}`));
  document.querySelectorAll(".nav-item[data-view]").forEach((button) => {
    const active = button.dataset.view === view;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  $("#page-title").textContent = viewTitles[view][0];
  $("#page-subtitle").textContent = viewTitles[view][1];
  closeMobileNavigation();
}

function closeMobileNavigation() {
  $("#sidebar").classList.remove("open");
  $("#sidebar-backdrop").classList.remove("visible");
}

function addMessage(role, text, copy = false, sources = []) {
  const wrap = document.createElement("article");
  wrap.className = `message ${role}`;
  const avatar = document.createElement("div");
  avatar.className = "message-avatar";
  avatar.textContent = role === "assistant" ? "R" : "Y";
  const body = document.createElement("div");
  body.className = "message-body";
  const label = document.createElement("div");
  label.className = "message-role";
  label.textContent = role === "assistant" ? "ResearchAI" : "You";
  const content = document.createElement("div");
  content.className = "message-text";
  content.dataset.rawText = text;
  if (role === "assistant") content.innerHTML = safeMessageMarkup(text);
  else content.textContent = text;
  body.append(label, content);
  if (sources.length) {
    const chips = document.createElement("div");
    chips.className = "message-citations";
    for (const source of sources) {
      const chip = document.createElement("span");
      chip.className = "citation-tag";
      chip.textContent = `[${source.citation}]`;
      chips.append(chip);
    }
    body.append(chips);
  }
  if (copy) {
    const copyButton = document.createElement("button");
    copyButton.className = "message-copy";
    copyButton.textContent = "Copy answer";
    copyButton.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(content.dataset.rawText);
        notify("Answer copied.");
      } catch {
        notify("Could not copy the answer.", true);
      }
    });
    body.append(copyButton);
  }
  wrap.append(avatar, body);
  $("#messages").append(wrap);
  wrap.scrollIntoView({ behavior: "smooth", block: "nearest" });
  return wrap;
}

function renderEvidence(sources) {
  $("#evidence-count").textContent = String(sources.length);
  $("#evidence-list").replaceChildren();
  $("#context-intro").textContent = sources.length
    ? "Relevant passages used to ground this answer."
    : "Relevant passages for your latest answer will appear here.";
  for (const source of sources) {
    const card = document.createElement("article");
    card.className = "evidence-card";
    const top = document.createElement("div");
    top.className = "evidence-top";
    const tag = document.createElement("span");
    tag.className = "citation-tag";
    tag.textContent = `[${source.citation}]`;
    const isLocalDocument = source.url.startsWith("researchai://");
    const title = document.createElement(isLocalDocument ? "span" : "a");
    if (!isLocalDocument) {
      title.href = source.url;
      title.target = "_blank";
      title.rel = "noopener noreferrer";
    } else {
      title.className = "evidence-title";
    }
    title.textContent = source.title;
    top.append(tag, title);
    const excerpt = document.createElement("p");
    excerpt.textContent = source.text;
    const domain = document.createElement("div");
    domain.className = "evidence-domain";
    try { domain.textContent = isLocalDocument ? "Uploaded document" : new URL(source.url).hostname; }
    catch { domain.textContent = source.url; }
    card.append(top, excerpt, domain);
    $("#evidence-list").append(card);
  }
}

async function streamChat(question, onSources, onToken) {
  const response = await fetch("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken },
    body: JSON.stringify({
      question, model: $("#model-select").value, session_id: activeSession,
      source_ids: [...selectedSources], stream: true,
    }),
  });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.error || `Request failed (${response.status})`);
  }
  if (!response.body) throw new Error("Streaming is not supported by this browser.");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let completed = null;

  function readEvent(block) {
    let eventName = "message";
    const dataLines = [];
    for (const line of block.split("\n")) {
      if (line.startsWith("event:")) eventName = line.slice(6).trim();
      else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
    }
    if (!dataLines.length) return;
    const data = JSON.parse(dataLines.join("\n"));
    if (eventName === "sources") onSources(data.sources || []);
    else if (eventName === "token") onToken(data.text || "");
    else if (eventName === "done") completed = data;
    else if (eventName === "error") throw new Error(data.error || "The response stream failed.");
  }

  try {
    while (true) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value || new Uint8Array(), { stream: !done }).replace(/\r\n/g, "\n");
      let boundary = buffer.indexOf("\n\n");
      while (boundary !== -1) {
        readEvent(buffer.slice(0, boundary));
        buffer = buffer.slice(boundary + 2);
        boundary = buffer.indexOf("\n\n");
      }
      if (done) break;
    }
    if (buffer.trim()) readEvent(buffer);
  } catch (error) {
    await reader.cancel();
    throw error;
  }
  if (!completed) throw new Error("The response stream ended before completion.");
  return completed;
}

function sourceCard(source) {
  const card = document.createElement("article");
  card.className = "library-card";
  card.dataset.search = `${source.title} ${source.domain} ${source.url}`.toLowerCase();
  const icon = document.createElement("span");
  icon.className = "source-file-icon";
  icon.textContent = source.kind === "document" ? "▤" : "↗";
  const details = document.createElement("div");
  details.className = "library-details";
  const title = document.createElement("strong");
  title.textContent = source.title;
  const meta = document.createElement("span");
  meta.textContent = `${source.kind === "document" ? "Uploaded document" : source.domain} · ${source.chunk_count} passages`;
  details.append(title, meta);
  const checkLabel = document.createElement("label");
  checkLabel.className = "source-select";
  const check = document.createElement("input");
  check.type = "checkbox";
  check.checked = selectedSources.has(source.id);
  check.setAttribute("aria-label", `Use ${source.title} in chat`);
  check.addEventListener("change", () => {
    if (check.checked) selectedSources.add(source.id);
    else selectedSources.delete(source.id);
    updateSelectedCount();
  });
  checkLabel.append(check, document.createTextNode("Use in chat"));
  if (source.kind === "document") {
    const reindex = document.createElement("button");
    reindex.className = "reindex-source";
    reindex.textContent = "Re-index";
    reindex.addEventListener("click", async () => {
      if (uploadInProgress) {
        notify("Wait for the current document task to finish.", true);
        return;
      }
      uploadInProgress = true;
      reindex.disabled = true;
      try {
        const job = await api(`/api/sources/${encodeURIComponent(source.id)}/reindex`, {
          method: "POST",
        });
        const completed = await monitorDocumentJob(job.job_id, job.filename);
        if (completed) {
          await Promise.all([loadSources(), loadDashboard()]);
          notify("Document re-indexed.");
        }
      } catch (error) { notify(error.message, true); }
      finally {
        uploadInProgress = false;
        reindex.disabled = false;
      }
    });
    card.append(icon, details, checkLabel, reindex);
  } else {
    card.append(icon, details, checkLabel);
  }
  const remove = document.createElement("button");
  remove.className = "icon-button delete-source";
  remove.textContent = "×";
  remove.title = "Remove source";
  remove.setAttribute("aria-label", `Remove ${source.title}`);
  remove.addEventListener("click", async () => {
    if (!confirm(`Remove "${source.title}" from your library?`)) return;
    try {
      await api(`/api/sources/${encodeURIComponent(source.id)}`, { method: "DELETE" });
      selectedSources.delete(source.id);
      await Promise.all([loadSources(), loadDashboard()]);
      notify("Source removed from your library.");
    } catch (error) { notify(error.message, true); }
  });
  card.append(remove);
  return card;
}

function updateSelectedCount() {
  $("#selected-count").textContent = selectedSources.size ? `${selectedSources.size} selected` : "All sources";
}

function renderSourceList() {
  sourceList.replaceChildren();
  if (!allSources.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.innerHTML = '<span class="empty-icon">▤</span><strong>No sources yet</strong><p>Add a webpage or upload a document to begin your research library.</p>';
    sourceList.append(empty);
  } else {
    for (const source of allSources) sourceList.append(sourceCard(source));
  }
  $("#library-count").textContent = String(allSources.length);
  $("#context-source-count").textContent = `${allSources.length} ${allSources.length === 1 ? "source" : "sources"}`;
  applySourceSearch();
  updateSelectedCount();
}

function applySourceSearch() {
  const query = $("#source-search").value.trim().toLowerCase();
  sourceList.querySelectorAll(".library-card").forEach((card) => {
    card.hidden = Boolean(query) && !card.dataset.search.includes(query);
  });
}

async function loadSources() {
  allSources = await api("/api/sources");
  for (const id of selectedSources) {
    if (!allSources.some((source) => source.id === id)) selectedSources.delete(id);
  }
  renderSourceList();
}

function makeSessionButton(session, compact = false) {
  const row = document.createElement("div");
  row.className = compact ? "session-row compact" : "session-row";
  const button = document.createElement("button");
  button.className = "session-item";
  button.dataset.sessionId = session.id;
  button.classList.toggle("active", activeSession === session.id);
  button.textContent = session.title;
  button.title = session.title;
  button.addEventListener("click", () => openSession(session.id));
  row.append(button);
  if (!compact) {
    const remove = document.createElement("button");
    remove.className = "icon-button history-delete";
    remove.textContent = "×";
    remove.setAttribute("aria-label", `Delete ${session.title}`);
    remove.addEventListener("click", async () => {
      if (!confirm(`Delete the research conversation "${session.title}"?`)) return;
      try {
        await api(`/api/sessions/${encodeURIComponent(session.id)}`, { method: "DELETE" });
        if (activeSession === session.id) {
          activeSession = null;
          currentAttachments = [];
          $("#messages").replaceChildren();
          $("#chat-empty").classList.remove("hidden");
          renderAttachmentList();
          renderEvidence([]);
        }
        await Promise.all([loadSessions(), loadDashboard()]);
        notify("Research conversation deleted.");
      } catch (error) { notify(error.message, true); }
    });
    const date = document.createElement("span");
    date.className = "history-date";
    date.textContent = formatDate(session.updated_at || session.created_at);
    row.append(date, remove);
  }
  return row;
}

function formatDate(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

async function loadSessions() {
  const sessions = await api("/api/sessions");
  const sidebar = $("#session-list");
  sidebar.replaceChildren();
  for (const session of sessions.slice(0, 6)) sidebar.append(makeSessionButton(session, true));

  const history = $("#history-list");
  history.replaceChildren();
  if (!sessions.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.innerHTML = '<span class="empty-icon">◷</span><strong>No research history yet</strong><p>Start a new conversation and it will be saved here.</p>';
    history.append(empty);
  } else {
    for (const session of sessions) history.append(makeSessionButton(session));
  }
}

async function openSession(sessionId) {
  try {
    const data = await api(`/api/sessions/${encodeURIComponent(sessionId)}`);
    activeSession = sessionId;
    currentAttachments = data.attachments || [];
    renderAttachmentList();
    $("#messages").replaceChildren();
    $("#chat-empty").classList.toggle("hidden", data.messages.length > 0);
    let latestSources = [];
    for (const message of data.messages) {
      const sources = message.role === "assistant" ? message.sources || [] : [];
      addMessage(message.role, message.content, message.role === "assistant", sources);
      if (sources.length) latestSources = sources;
    }
    renderEvidence(latestSources);
    await loadSessions();
    navigate("chat");
  } catch (error) { notify(error.message, true); }
}

async function loadDashboard() {
  const data = await api("/api/dashboard");
  $("#stat-documents").textContent = String(data.total_documents);
  $("#stat-processed").textContent = String(data.processed_documents);
  $("#stat-questions").textContent = String(data.total_questions);
  $("#dashboard-model").textContent = $("#model-select").value || data.current_model;
  $("#dashboard-embedding").textContent = data.embedding_model;
  $("#settings-embedding").textContent = data.embedding_model;
  $("#settings-chunk-size").value = String(data.chunk_size);
  $("#settings-chunk-overlap").value = String(data.chunk_overlap);
  $("#settings-chunk-overlap").max = String(Math.floor(data.chunk_size / 2));
  $("#settings-retrieval").value = String(data.retrieval_count);
  const activity = $("#dashboard-activity");
  activity.replaceChildren();
  if (!data.recent_sessions.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "Your recent research will appear here.";
    activity.append(empty);
  } else {
    for (const session of data.recent_sessions) {
      const button = document.createElement("button");
      button.className = "activity-item";
      const icon = document.createElement("span");
      icon.className = "activity-icon";
      icon.textContent = "✳";
      const title = document.createElement("span");
      title.className = "activity-title";
      title.textContent = session.title;
      const date = document.createElement("time");
      date.textContent = formatDate(session.created_at);
      button.append(icon, title, date);
      button.addEventListener("click", () => openSession(session.id));
      activity.append(button);
    }
  }
}

function updateUploadProgress(filename, percent, status, error = false) {
  $("#upload-progress").classList.remove("hidden");
  $("#upload-filename").textContent = filename;
  $("#upload-percent").textContent = `${percent}%`;
  $("#upload-progress-bar").value = percent;
  $("#upload-status").textContent = status;
  $("#upload-status").classList.toggle("progress-error", error);
}

async function monitorDocumentJob(jobId, filename, onProgress = null) {
  for (let attempt = 0; attempt < 1200; attempt += 1) {
    const job = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
    const status = job.status === "completed" ? "Indexed and ready"
      : job.status === "failed" ? job.error
        : `${job.stage[0].toUpperCase()}${job.stage.slice(1)} document…`;
    if (onProgress) onProgress(job, status);
    else updateUploadProgress(filename, job.progress, status, job.status === "failed");
    if (job.status === "completed") return true;
    if (job.status === "failed") return false;
    await new Promise((resolve) => setTimeout(resolve, 600));
  }
  throw new Error("Document processing is taking longer than expected. Check its status and try again.");
}

function renderAttachmentList() {
  const list = $("#attachment-list");
  list.replaceChildren();
  for (const attachment of currentAttachments) {
    const chip = document.createElement("div");
    chip.className = "attachment-chip";
    const label = document.createElement("span");
    label.textContent = `✓ ${attachment.title}`;
    label.title = attachment.title;
    chip.append(label);
    list.append(chip);
  }
  for (const file of pendingAttachments) {
    const chip = document.createElement("div");
    chip.className = "attachment-chip";
    const label = document.createElement("span");
    label.textContent = file.name;
    label.title = file.name;
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "×";
    remove.setAttribute("aria-label", `Remove ${file.name}`);
    remove.addEventListener("click", () => {
      pendingAttachments = pendingAttachments.filter((item) => item !== file);
      renderAttachmentList();
    });
    chip.append(label, remove);
    list.append(chip);
  }
  list.hidden = currentAttachments.length === 0 && pendingAttachments.length === 0;
}

function addPendingAttachments(files) {
  const supported = new Set(["pdf", "docx", "txt"]);
  const maxBytes = 20 * 1024 * 1024;
  for (const file of files) {
    const extension = file.name.toLowerCase().split(".").pop();
    if (!supported.has(extension)) {
      notify(`${file.name}: choose a PDF, DOCX, or TXT document.`, true);
      continue;
    }
    if (!file.size || file.size > maxBytes) {
      notify(`${file.name}: choose a non-empty document smaller than 20 MB.`, true);
      continue;
    }
    if (pendingAttachments.length + currentAttachments.length >= 10) {
      notify("A conversation can have at most 10 attached documents.", true);
      break;
    }
    if (pendingAttachments.some((item) => item.name === file.name && item.size === file.size)) {
      continue;
    }
    pendingAttachments.push(file);
  }
  renderAttachmentList();
}

async function uploadChatAttachment(file, sessionId) {
  const result = await new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    const formData = new FormData();
    formData.append("file", file);
    formData.append("session_id", sessionId);
    request.open("POST", "/api/documents");
    request.setRequestHeader("X-CSRF-Token", csrfToken);
    request.upload.addEventListener("progress", (event) => {
      if (event.lengthComputable) {
        const percent = Math.round((event.loaded / event.total) * 100);
        $("#attachment-status").textContent = `Uploading ${file.name} · ${percent}%`;
      }
    });
    request.addEventListener("load", () => {
      let data = {};
      try { data = JSON.parse(request.responseText); }
      catch { reject(new Error(`Upload failed (${request.status}).`)); return; }
      if (request.status < 200 || request.status >= 300) {
        reject(new Error(data.error || `Upload failed (${request.status}).`));
        return;
      }
      resolve(data);
    });
    request.addEventListener("error", () => reject(new Error("The attachment upload could not reach ResearchAI.")));
    request.addEventListener("timeout", () => reject(new Error("The attachment upload timed out.")));
    request.timeout = 120000;
    request.send(formData);
  });

  if (result.job_id) {
    for (let attempt = 0; attempt < 1200; attempt += 1) {
      const job = await api(`/api/jobs/${encodeURIComponent(result.job_id)}`);
      $("#attachment-status").textContent = job.status === "completed"
        ? `${file.name} · Indexed and ready`
        : job.status === "failed"
          ? `${file.name} · ${job.error}`
          : `${file.name} · ${job.stage} · ${job.progress}%`;
      $("#attachment-status").classList.toggle("progress-error", job.status === "failed");
      if (job.status === "failed") throw new Error(job.error || "Document processing failed.");
      if (job.status === "completed") break;
      if (attempt === 1199) throw new Error("Document processing is taking longer than expected.");
      await new Promise((resolve) => setTimeout(resolve, 600));
    }
  } else {
    $("#attachment-status").textContent = `${file.name} · Already indexed; attached to this conversation`;
  }

  currentAttachments.push({ id: result.source_id, title: file.name });
  pendingAttachments = pendingAttachments.filter((item) => item !== file);
  renderAttachmentList();
}

async function resumeActiveDocumentJob() {
  try {
    const jobs = await api("/api/jobs/active");
    if (!jobs.length) return;
    const job = jobs[0];
    uploadInProgress = true;
    const completed = await monitorDocumentJob(job.id, job.filename);
    if (completed) await Promise.all([loadSources(), loadDashboard()]);
  } catch (error) {
    notify(error.message, true);
  } finally {
    uploadInProgress = false;
  }
}

async function uploadDocument(file) {
  if (uploadInProgress) {
    notify("Wait for the current document task to finish.", true);
    return;
  }
  const extension = file.name.toLowerCase().split(".").pop();
  if (!["pdf", "docx", "txt"].includes(extension)) {
    notify("Choose a PDF, DOCX, or TXT document.", true);
    return;
  }
  if (!file.size || file.size > 20 * 1024 * 1024) {
    notify("Choose a non-empty document smaller than 20 MB.", true);
    return;
  }
  uploadInProgress = true;
  updateUploadProgress(file.name, 0, "Uploading document…");
  try {
    const job = await new Promise((resolve, reject) => {
      const request = new XMLHttpRequest();
      const formData = new FormData();
      formData.append("file", file);
      request.open("POST", "/api/documents");
      request.setRequestHeader("X-CSRF-Token", csrfToken);
      request.upload.addEventListener("progress", (event) => {
        if (event.lengthComputable) {
          const progress = Math.round((event.loaded / event.total) * 100);
          updateUploadProgress(file.name, progress, "Uploading document…");
        }
      });
      request.addEventListener("load", () => {
        let response = {};
        try { response = JSON.parse(request.responseText); }
        catch { reject(new Error(`Upload failed (${request.status}).`)); return; }
        if (request.status < 200 || request.status >= 300) {
          reject(new Error(response.error || `Upload failed (${request.status}).`));
          return;
        }
        resolve(response);
      });
      request.addEventListener("error", () => reject(new Error("The document upload could not reach ResearchAI.")));
      request.addEventListener("timeout", () => reject(new Error("The document upload timed out.")));
      request.timeout = 120000;
      request.send(formData);
    });
    if (!job.job_id) {
      await Promise.all([loadSources(), loadDashboard()]);
      updateUploadProgress(file.name, 100, "Already indexed; added to your library.");
      notify("This document was already indexed and is ready.");
      return;
    }
    updateUploadProgress(file.name, 2, "Upload complete. Preparing document…");
    const completed = await monitorDocumentJob(job.job_id, job.filename);
    if (completed) {
      await Promise.all([loadSources(), loadDashboard()]);
      notify("Document indexed successfully.");
    } else {
      notify($("#upload-status").textContent, true);
    }
  } catch (error) {
    updateUploadProgress(file.name, 0, error.message, true);
    notify(error.message, true);
  } finally {
    uploadInProgress = false;
    $("#file-input").value = "";
  }
}

async function loadHealth() {
  try {
    const health = await api("/api/health");
    const online = Boolean(health.ollama);
    $("#connection-dot").classList.toggle("online", online);
    $("#connection-dot").classList.toggle("offline", !online);
    $("#connection-label").textContent = online ? "Ollama connected" : "Ollama unavailable";
    $("#stat-status").textContent = online ? "Connected" : "Unavailable";
    $("#stat-status").classList.toggle("status-online", online);
    $("#stat-status").classList.toggle("status-offline", !online);
    if (health.models) {
      for (const option of $("#model-select").options) {
        const installed = health.models.includes(option.value);
        option.disabled = !installed;
        if (!installed) option.textContent = `${option.textContent.replace(/ \(not installed\)$/, "")} (not installed)`;
      }
      if (!health.models.includes($("#model-select").value)) {
        const available = [...$("#model-select").options].find((option) => !option.disabled);
        if (available) $("#model-select").value = available.value;
      }
      $("#dashboard-model").textContent = $("#model-select").value;
      $("#model-hint").textContent = health.models.length
        ? `Installed: ${health.models.join(", ")}`
        : "No local answer models were found in Ollama.";
    }
  } catch {
    $("#connection-dot").classList.add("offline");
    $("#connection-label").textContent = "Ollama unavailable";
    $("#stat-status").textContent = "Unavailable";
    $("#stat-status").classList.add("status-offline");
  }
}

async function addSource(url) {
  const button = $("#add-button");
  button.disabled = true;
  button.textContent = "Indexing…";
  try {
    const source = await api("/api/sources", { method: "POST", body: JSON.stringify({ url }) });
    await Promise.all([loadSources(), loadDashboard()]);
    $("#url-input").value = "";
    notify(`“${source.title}” indexed successfully.`);
  } catch (error) { notify(error.message, true); }
  finally {
    button.disabled = false;
    button.innerHTML = 'Add source <span>→</span>';
  }
}

async function sendQuestion(question) {
  const cleanedQuestion = question.trim();
  if (!cleanedQuestion) return;
  if (uploadInProgress) {
    notify("Wait for document processing to finish.", true);
    return;
  }
  if (pendingAttachments.length) {
    const files = [...pendingAttachments];
    uploadInProgress = true;
    $("#send-button").disabled = true;
    $("#attach-button").disabled = true;
    try {
      if (!activeSession) {
        const created = await api("/api/sessions", { method: "POST", body: "{}" });
        activeSession = created.id;
      }
      for (const file of files) {
        await uploadChatAttachment(file, activeSession);
      }
      await Promise.all([loadSources(), loadDashboard(), loadSessions()]);
    } catch (error) {
      $("#attachment-status").textContent = error.message;
      $("#attachment-status").classList.add("progress-error");
      notify(error.message, true);
      return;
    } finally {
      uploadInProgress = false;
      $("#send-button").disabled = false;
      $("#attach-button").disabled = false;
    }
  }
  navigate("chat");
  $("#chat-empty").classList.add("hidden");
  $("#question-input").value = "";
  $("#question-input").style.height = "auto";
  addMessage("user", cleanedQuestion);
  const typing = document.createElement("article");
  typing.className = "message assistant";
  typing.innerHTML = '<div class="message-avatar">R</div><div class="message-body"><div class="message-role">ResearchAI</div><div class="typing" aria-label="ResearchAI is thinking"><i></i><i></i><i></i></div></div>';
  $("#messages").append(typing);
  $("#send-button").disabled = true;
  let responseSources = [];
  let responseMessage = null;
  let answerText = "";
  try {
    const data = await streamChat(
      cleanedQuestion,
      (sources) => {
        responseSources = sources;
        renderEvidence(sources);
      },
      (token) => {
        if (!responseMessage) {
          typing.remove();
          responseMessage = addMessage("assistant", "", true, responseSources);
        }
        answerText += token;
        const content = $(".message-text", responseMessage);
        content.dataset.rawText = answerText;
        content.innerHTML = safeMessageMarkup(answerText);
      },
    );
    activeSession = data.session_id;
    typing.remove();
    if (!responseMessage) {
      addMessage("assistant", data.answer, true, data.sources);
    } else {
      const content = $(".message-text", responseMessage);
      content.dataset.rawText = data.answer;
      content.innerHTML = safeMessageMarkup(data.answer);
    }
    renderEvidence(data.sources);
    await Promise.all([loadSessions(), loadDashboard()]);
  } catch (error) {
    typing.remove();
    addMessage("assistant", error.message);
    notify(error.message, true);
  } finally {
    $("#send-button").disabled = false;
    $("#attachment-status").textContent = "";
    $("#attachment-status").classList.remove("progress-error");
  }
}

async function startNewSession() {
  try {
    const result = await api("/api/sessions", { method: "POST", body: "{}" });
    activeSession = result.id;
    $("#messages").replaceChildren();
    $("#chat-empty").classList.remove("hidden");
    $("#question-input").value = "";
    pendingAttachments = [];
    currentAttachments = [];
    renderAttachmentList();
    $("#attachment-status").textContent = "";
    renderEvidence([]);
    await Promise.all([loadSessions(), loadDashboard()]);
    navigate("chat");
    $("#question-input").focus();
  } catch (error) { notify(error.message, true); }
}

$("#add-form").addEventListener("submit", (event) => {
  event.preventDefault();
  addSource($("#url-input").value.trim());
});
$("#chat-form").addEventListener("submit", (event) => {
  event.preventDefault();
  sendQuestion($("#question-input").value);
});
$("#question-input").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    $("#chat-form").requestSubmit();
  }
});
$("#question-input").addEventListener("input", (event) => {
  event.target.style.height = "auto";
  event.target.style.height = `${Math.min(event.target.scrollHeight, 160)}px`;
});
document.querySelectorAll(".nav-item[data-view]").forEach((button) => {
  button.addEventListener("click", () => navigate(button.dataset.view));
});
document.querySelectorAll("[data-go]").forEach((button) => button.addEventListener("click", () => navigate(button.dataset.go)));
document.querySelectorAll(".suggestion[data-question]").forEach((button) => {
  button.addEventListener("click", () => sendQuestion(button.dataset.question));
});
$("#new-session").addEventListener("click", startNewSession);
$("#history-new").addEventListener("click", startNewSession);
$("#source-search").addEventListener("input", applySourceSearch);
$("#settings-chunk-size").addEventListener("input", (event) => {
  $("#settings-chunk-overlap").max = String(Math.floor(Number(event.target.value) / 2));
});
$("#rag-settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const settings = {
    chunk_size: Number($("#settings-chunk-size").value),
    chunk_overlap: Number($("#settings-chunk-overlap").value),
    retrieval_count: Number($("#settings-retrieval").value),
  };
  try {
    const saved = await api("/api/settings", {
      method: "PUT",
      body: JSON.stringify(settings),
    });
    $("#settings-chunk-size").value = String(saved.chunk_size);
    $("#settings-chunk-overlap").value = String(saved.chunk_overlap);
    $("#settings-retrieval").value = String(saved.retrieval_count);
    notify("Retrieval settings saved.");
  } catch (error) { notify(error.message, true); }
});
$("#browse-files").addEventListener("click", (event) => {
  event.stopPropagation();
  $("#file-input").click();
});
$("#file-input").addEventListener("change", (event) => {
  if (event.target.files?.[0]) uploadDocument(event.target.files[0]);
});
$("#attach-button").addEventListener("click", () => $("#attachment-input").click());
$("#attachment-input").addEventListener("change", (event) => {
  addPendingAttachments([...event.target.files]);
  event.target.value = "";
});
$("#upload-dropzone").addEventListener("click", (event) => {
  if (event.target.id !== "browse-files") $("#file-input").click();
});
$("#upload-dropzone").addEventListener("keydown", (event) => {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    $("#file-input").click();
  }
});
["dragenter", "dragover"].forEach((eventName) => {
  $("#upload-dropzone").addEventListener(eventName, (event) => {
    event.preventDefault();
    $("#upload-dropzone").classList.add("drag-over");
  });
});
["dragleave", "drop"].forEach((eventName) => {
  $("#upload-dropzone").addEventListener(eventName, (event) => {
    event.preventDefault();
    $("#upload-dropzone").classList.remove("drag-over");
  });
});
$("#upload-dropzone").addEventListener("drop", (event) => {
  if (event.dataTransfer.files[0]) uploadDocument(event.dataTransfer.files[0]);
});
$("#mobile-menu").addEventListener("click", () => {
  $("#sidebar").classList.add("open");
  $("#sidebar-backdrop").classList.add("visible");
});
$("#sidebar-backdrop").addEventListener("click", closeMobileNavigation);
$("#theme-toggle").addEventListener("click", () => {
  const dark = !document.body.classList.contains("dark");
  document.body.classList.toggle("dark", dark);
  localStorage.setItem("researchai-dark", dark ? "1" : "0");
});
document.querySelectorAll("[data-theme-choice]").forEach((button) => {
  button.addEventListener("click", () => {
    const dark = button.dataset.themeChoice === "dark";
    document.body.classList.toggle("dark", dark);
    localStorage.setItem("researchai-dark", dark ? "1" : "0");
  });
});
$("#model-select").addEventListener("change", (event) => {
  localStorage.setItem("researchai-model", event.target.value);
  $("#dashboard-model").textContent = event.target.value;
});
$("#clear-conversation").addEventListener("click", async () => {
  if (!activeSession) {
    $("#messages").replaceChildren();
    $("#chat-empty").classList.remove("hidden");
    renderEvidence([]);
    return;
  }
  if (!confirm("Delete this conversation and start a fresh one?")) return;
  try {
    await api(`/api/sessions/${encodeURIComponent(activeSession)}`, { method: "DELETE" });
    activeSession = null;
    currentAttachments = [];
    $("#messages").replaceChildren();
    $("#chat-empty").classList.remove("hidden");
    renderAttachmentList();
    renderEvidence([]);
    await Promise.all([loadSessions(), loadDashboard()]);
    notify("Conversation cleared.");
  } catch (error) { notify(error.message, true); }
});

if (localStorage.getItem("researchai-dark") === "1") document.body.classList.add("dark");
const savedModel = localStorage.getItem("researchai-model");
if (savedModel && [...$("#model-select").options].some((option) => option.value === savedModel)) {
  $("#model-select").value = savedModel;
}

initializeAuthentication();
