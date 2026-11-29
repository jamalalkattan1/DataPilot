const state = {
  connected: false,
  columns: [],
  rows: [],
  filteredRows: [],
  sortCol: null,
  sortDir: 1,
  page: 1,
  pageSize: 25,
  activeConversationId: null,
};
const access = document.body.dataset;
const advanced = access.workspaceRole !== "user";

// Display only (exports keep the exact values): a fractional number is shown with at most 2 decimals and digit grouping;
// whole numbers (ids, years, counts) are shown as stored.
function numericColumn(rows, col) {
  const vals = (rows || []).map(r => r[col]).filter(v => v !== null && v !== undefined);
  return vals.length > 0 && vals.every(v => typeof v === "number");
}

function displayValue(v) {
  if (v === null || v === undefined) return "";
  if (typeof v === "number" && Number.isFinite(v) && !Number.isInteger(v)) return v.toLocaleString(undefined, { maximumFractionDigits: 2 });
  return String(v);
}
const chatLog = document.getElementById("chat-log");
const chatEmpty = document.getElementById("chat-empty").cloneNode(true);
const sidebar = document.getElementById("sidebar");
const sidebarToggle = document.getElementById("sidebar-toggle");
const profileMenu = document.getElementById("profile-menu");
let latestResult = null;

async function apiFetch(url, options) {
  const resp = await fetch(url, options);
  if (resp.status === 401) {
    window.location.href = "/login";
    throw new Error("Not logged in");
  }
  return resp;
}

function setSidebar(open) {
  sidebar.classList.toggle("is-open", open);
  sidebarToggle.setAttribute("aria-expanded", String(open));
}

sidebarToggle.addEventListener("click", () => setSidebar(!sidebar.classList.contains("is-open")));
document.addEventListener("pointerdown", (e) => {
  if (!profileMenu.contains(e.target)) profileMenu.open = false;
  if (!sidebar.contains(e.target) && !sidebarToggle.contains(e.target)) setSidebar(false);
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (profileMenu.open) {
    profileMenu.open = false;
    profileMenu.querySelector("summary").focus();
  } else if (sidebar.classList.contains("is-open")) {
    setSidebar(false);
    sidebarToggle.focus();
  }
});

document.getElementById("logout-btn").addEventListener("click", async () => {
  await apiFetch("/api/auth/logout", { method: "POST" });
  window.location.href = "/login";
});

/// ---------- Small UI helpers: icons, toasts, confirmation dialog ----------
const ICONS = {
  more: '<circle cx="5" cy="12" r="1.4"/><circle cx="12" cy="12" r="1.4"/><circle cx="19" cy="12" r="1.4"/>',
  edit: '<path d="M4 20h4L19 9l-4-4L4 16v4Z"/><path d="m13.5 6.5 4 4"/>',
  trash: '<path d="M4 7h16M10 11v6m4-6v6M6 7l1 12.5A1.5 1.5 0 0 0 8.5 21h7a1.5 1.5 0 0 0 1.5-1.5L18 7M9 7V4.5h6V7"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
  partial: '<circle cx="12" cy="12" r="8"/><path d="M12 4a8 8 0 0 1 0 16Z" fill="currentColor"/>',
  cross: '<path d="m6.5 6.5 11 11m0-11-11 11"/>',
  undo: '<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11"/>',
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
  note: '<circle cx="12" cy="12" r="8.5"/><path d="M12 11v5m0-8.2v.2"/>',
  spark: '<path d="M12 3.5 13.8 10l6.7 2-6.7 2L12 20.5 10.2 14l-6.7-2 6.7-2Z"/>',
  camera: '<path d="M4 8.5A1.5 1.5 0 0 1 5.5 7H8l1.5-2.5h5L16 7h2.5A1.5 1.5 0 0 1 20 8.5v9a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 17.5Z"/><circle cx="12" cy="13" r="3.5"/>',
  copy: '<rect x="8.5" y="8.5" width="11" height="11" rx="1.5"/><path d="M15.5 8.5V6a1.5 1.5 0 0 0-1.5-1.5H6A1.5 1.5 0 0 0 4.5 6v8A1.5 1.5 0 0 0 6 15.5h2.5"/>',
  rows: '<rect x="3.5" y="4.5" width="17" height="15" rx="1.5"/><path d="M3.5 9.5h17m-17 5h17"/>',
};
function iconEl(name, cls = "icon") {
  const span = document.createElement("span");
  span.innerHTML = `<svg class="${cls}" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name] || ""}</svg>`;
  return span.firstElementChild;
}

const toastHost = (() => {
  const host = document.createElement("div");
  host.className = "toast-host";
  host.setAttribute("role", "status");
  host.setAttribute("aria-live", "polite");
  document.body.appendChild(host);
  return host;
})();

// A short confirmation at the bottom of the screen; `action` adds one button (e.g. Undo) that is available while it is shown.
function toast(message, { action, onAction, kind = "", timeout = 5000 } = {}) {
  const t = el("div", { class: "toast" + (kind ? " " + kind : "") }, el("span", { text: message }));
  let timer;
  const close = () => { clearTimeout(timer); t.classList.add("leaving"); setTimeout(() => t.remove(), 180); };
  if (action) {
    t.appendChild(el("button", { type: "button", class: "toast-action", text: action, onclick: () => { close(); if (onAction) onAction(); } }));
  }
  t.appendChild(el("button", { type: "button", class: "toast-close", "aria-label": "Dismiss", onclick: close }, iconEl("cross")));
  toastHost.appendChild(t);
  timer = setTimeout(close, timeout);
  return close;
}

// Accessible replacement for window.confirm: resolves true when the user confirms.
function confirmDialog({ title, body, confirmText = "Confirm", danger = false }) {
  return new Promise(resolve => {
    const ok = el("button", { type: "button", class: danger ? "btn-danger" : "btn-primary", text: confirmText });
    const cancel = el("button", { type: "button", class: "btn-secondary", text: "Cancel" });
    const dlg = el("dialog", { class: "confirm-dialog", "aria-labelledby": "confirm-title" },
      el("h2", { id: "confirm-title", text: title }), body ? el("p", { text: body }) : null,
      el("div", { class: "confirm-actions" }, cancel, ok));
    const done = value => { dlg.close(); dlg.remove(); resolve(value); };
    ok.addEventListener("click", () => done(true));
    cancel.addEventListener("click", () => done(false));
    dlg.addEventListener("cancel", e => { e.preventDefault(); done(false); });
    document.body.appendChild(dlg);
    dlg.showModal();
    cancel.focus();
  });
}

window.DataPilotConfirm = (...args) => confirmDialog(...args);   // shared with manage.js

// ---------- Conversation history ----------
function parseIso(iso) {
  return new Date(/(?:Z|[+-]\d{2}:\d{2})$/i.test(iso) ? iso : iso + "Z");
}

function timeAgo(iso) {
  const date = parseIso(iso);
  const diffSec = (Date.now() - date.getTime()) / 1000;
  if (diffSec < 60) return "just now";
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
  if (diffSec < 604800) return `${Math.floor(diffSec / 86400)}d ago`;
  return date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function historyGroup(iso) {
  const d = parseIso(iso), now = new Date();
  const startOfDay = x => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const days = Math.round((startOfDay(now) - startOfDay(d)) / 86400000);
  if (days <= 0) return "Today";
  if (days === 1) return "Yesterday";
  if (days < 7) return "Previous 7 days";
  if (days < 30) return "Previous 30 days";
  return "Older";
}

const HISTORY_ICON = `<svg viewBox="0 0 24 24" fill="none"><path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5Z" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

let openHistoryMenu = null;
function closeHistoryMenu() {
  if (!openHistoryMenu) return;
  openHistoryMenu.menu.remove();
  openHistoryMenu.trigger.setAttribute("aria-expanded", "false");
  openHistoryMenu.row.classList.remove("menu-open");
  openHistoryMenu = null;
}
document.addEventListener("click", e => {
  if (openHistoryMenu && !openHistoryMenu.menu.contains(e.target) && !openHistoryMenu.trigger.contains(e.target)) closeHistoryMenu();
});
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && openHistoryMenu) {
    const trigger = openHistoryMenu.trigger;
    closeHistoryMenu();
    trigger.focus();
  }
});

function conversationTitle(c) {
  return c.title.replace(/^Chat about (.+) database$/, (_, db) => databaseLabel(db) + " conversation");
}

function startNewChat() {
  state.connected = false;
  state.activeConversationId = null;
  stopIndexPolling();
  clearSchemaDetails();
  showConnection(false);
  clearResults();
  resetChat();
}

async function deleteConversation(c) {
  const ok = await confirmDialog({ title: "Delete this conversation?",
                                   body: `“${conversationTitle(c)}” and its messages will be deleted. This cannot be undone.`,
                                   confirmText: "Delete", danger: true });
  if (!ok) return;
  const resp = await apiFetch(`/api/conversations/${c.id}`, { method: "DELETE" });
  const data = await resp.json().catch(() => ({}));
  if (!data.ok) { toast(data.error || "The conversation could not be deleted.", { kind: "error" }); return; }
  if (c.id === state.activeConversationId) {
    state.activeConversationId = null;
    if (state.connected) resetChat();
  }
  toast("Conversation deleted.");
  loadHistoryList();
}

async function apiPatch(url, body) {
  const r = await apiFetch(url, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  let data = {};
  try { data = await r.json(); } catch (_e) { data = { ok: false, error: `Request failed (HTTP ${r.status})` }; }
  return { status: r.status, data };
}

function renameConversation(c, row) {
  const item = row.querySelector(".history-item");
  const titleEl = item.querySelector(".h-title");
  const input = el("input", { class: "h-rename", type: "text", value: conversationTitle(c), maxlength: "120", "aria-label": "Conversation name" });
  item.classList.add("renaming");
  titleEl.replaceWith(input);
  input.focus();
  input.select();
  let finished = false;
  const finish = async save => {
    if (finished) return;
    finished = true;
    const title = input.value.trim();
    if (!save || !title || title === conversationTitle(c)) { loadHistoryList(); return; }
    const { data } = await apiPatch(`/api/conversations/${c.id}`, { title });
    if (!data.ok) toast(data.error || "The conversation could not be renamed.", { kind: "error" });
    else toast("Conversation renamed.");
    loadHistoryList();
  };
  input.addEventListener("click", e => e.stopPropagation());
  input.addEventListener("keydown", e => {
    e.stopPropagation();
    if (e.key === "Enter") { e.preventDefault(); finish(true); }
    if (e.key === "Escape") { e.preventDefault(); finish(false); }
  });
  input.addEventListener("blur", () => finish(true));
}

function showHistoryMenu(c, row, trigger) {
  const wasOpen = openHistoryMenu && openHistoryMenu.trigger === trigger;
  closeHistoryMenu();
  if (wasOpen) return;
  const item = (icon, label, onclick, cls = "") => el("button", { type: "button", role: "menuitem", class: "menu-item " + cls, onclick: e => {
    e.stopPropagation();
    closeHistoryMenu();
    onclick();
  } }, iconEl(icon), el("span", { text: label }));
  const menu = el("div", { class: "row-menu", role: "menu", "aria-label": "Conversation actions" },
    item("edit", "Rename", () => renameConversation(c, row)),
    item("trash", "Delete", () => deleteConversation(c), "danger"));
  row.appendChild(menu);
  row.classList.add("menu-open");
  trigger.setAttribute("aria-expanded", "true");
  openHistoryMenu = { menu, trigger, row };
  // open upwards when the menu would go under the pinned account card or past the bottom of the screen
  const footer = document.querySelector(".sidebar-footer");
  const limit = footer ? footer.getBoundingClientRect().top : window.innerHeight;
  if (menu.getBoundingClientRect().bottom > limit - 4) menu.classList.add("up");
  menu.querySelector("button").focus();
  menu.addEventListener("keydown", e => {
    const items = [...menu.querySelectorAll("button")];
    const i = items.indexOf(document.activeElement);
    if (e.key === "ArrowDown") { e.preventDefault(); items[(i + 1) % items.length].focus(); }
    if (e.key === "ArrowUp") { e.preventDefault(); items[(i - 1 + items.length) % items.length].focus(); }
  });
}

async function loadHistoryList() {
  const list = document.getElementById("history-list");
  const resp = await apiFetch("/api/conversations");
  const data = await resp.json();
  closeHistoryMenu();
  if (!data.ok) {
    list.textContent = data.error || "Conversations are unavailable.";
    return;
  }
  list.innerHTML = "";
  document.getElementById("clear-history-btn")?.classList.toggle("hidden", !data.conversations.length);
  if (!data.conversations.length) {
    list.innerHTML = '<p class="history-empty">No conversations yet. Your questions will appear here.</p>';
    return;
  }
  let group = null;
  data.conversations.forEach(c => {
    const g = historyGroup(c.created_at);
    if (g !== group) {
      group = g;
      list.appendChild(el("p", { class: "history-group", text: g }));
    }
    const title = conversationTitle(c);
    const active = c.id === state.activeConversationId;
    const row = el("div", { class: "history-row" + (active ? " active" : "") });
    const button = document.createElement("button");
    button.type = "button";
    button.title = title;
    button.setAttribute("aria-current", String(active));
    button.className = "history-item" + (active ? " active" : "");
    button.innerHTML = `
      <span class="h-icon">${HISTORY_ICON}</span>
      <span class="h-body">
        <span class="h-title"></span>
        <span class="h-time">${timeAgo(c.created_at)}</span>
      </span>`;
    button.querySelector(".h-title").textContent = title;
    button.addEventListener("click", () => { if (!button.classList.contains("renaming")) resumeConversation(c.id); });
    const more = el("button", { type: "button", class: "h-more", "aria-label": `Actions for ${title}`, "aria-haspopup": "menu",
                                "aria-expanded": "false", title: "Rename or delete" }, iconEl("more"));
    more.addEventListener("click", e => { e.stopPropagation(); showHistoryMenu(c, row, more); });
    row.append(button, more);
    list.appendChild(row);
  });
}

document.getElementById("new-chat-btn").addEventListener("click", () => {
  startNewChat();
  showPage("chat", true);
  loadHistoryList();
});

document.getElementById("clear-history-btn")?.addEventListener("click", async () => {
  const ok = await confirmDialog({ title: "Clear all conversations?",
    body: "Every conversation in your history and its messages will be deleted. Confirmed knowledge and feedback are kept. This cannot be undone.",
    confirmText: "Clear all", danger: true });
  if (!ok) return;
  const resp = await apiFetch("/api/conversations", { method: "DELETE" });
  const data = await resp.json().catch(() => ({}));
  if (!data.ok) { toast(data.error || "The history could not be cleared.", { kind: "error" }); return; }
  state.activeConversationId = null;
  if (state.connected) resetChat();
  toast(`${data.deleted} conversation${data.deleted === 1 ? "" : "s"} deleted.`);
  loadHistoryList();
});

async function resumeConversation(convoId) {
  showPage("chat", true);
  const resp = await apiFetch(`/api/conversations/${convoId}/resume`, { method: "POST" });
  const data = await resp.json();
  if (!data.ok) {
    if (resp.status === 400) {
      const history = await (await apiFetch(`/api/conversations/${convoId}`)).json();
      if (history.ok) {
        state.connected = false;
        state.activeConversationId = convoId;
        stopIndexPolling();
        clearSchemaDetails();
        showConnection(false);
        clearResults();
        resetChat();
        addBubble("info", "You can read this conversation here. Choose a database to start a new one.");
        if (advanced) {
          chatLog.appendChild(el("div", { class: "msg" },
            el("button", { type: "button", class: "btn-secondary small", "data-go-to": "connections", text: "Choose a database" })));
        }
        renderHistory(history.messages);
        loadHistoryList();
        return;
      }
    }
    addBubble("error", data.error);
    return;
  }
  state.connected = true;
  state.activeConversationId = convoId;
  clearSchemaDetails();
  renderSchema(data.tables || []);
  startIndexPolling(data.index);
  showConnection(true, data);
  clearResults();

  resetChat();
  renderHistory(data.messages);
  loadHistoryList();
}

function renderHistory(messages) {
  messages.forEach(m => {
    if (m.role === "user") addBubble("user", m.content);
    else if (m.role === "assistant") {
      const { body } = answerCard({ label: "Answer" });
      withCard(body, () => {
        addBubble("assistant", m.content);
        addSqlDisclosure(m.sql, null);
      });
    }
    else addBubble("error", m.content);
  });
  chatLog.scrollTop = chatLog.scrollHeight;
}

// ---------- Saved connections ----------
async function loadSavedConnections() {
  const resp = await apiFetch("/api/connections");
  const data = await resp.json();
  if (!data.ok) {
    if (advanced && access.canConnect !== "true") document.getElementById("connections-empty").classList.remove("hidden");
    return;
  }
  const picker = document.getElementById("chat-saved-connection");
  if (picker) {
    picker.replaceChildren(el("option", { value: "", text: "Choose a connection" }),
      ...data.connections.map(c => el("option", { value: c.id, text: c.name })));
    document.getElementById("chat-connection-picker").classList.toggle("hidden", !data.connections.length);
    document.getElementById("chat-connect-btn").disabled = true;
    state.hasSharedConnection = data.connections.length > 0;
    if (!state.hasSharedConnection) {      // databases shared for viewing only: say so instead of "nothing shared"
      try {
        const st = await (await apiFetch("/api/access/status")).json();
        state.viewOnlyDatabases = st.ok ? st.databases.filter(d => !d.can_ask).map(d => d.name) : [];
      } catch (_e) { state.viewOnlyDatabases = []; }
    }
    const help = document.getElementById("chat-connection-help");
    if (help) {
      help.replaceChildren(sharedConnectionHelp());
      if (state.viewOnlyDatabases?.length) help.appendChild(el("span", { class: "help-action" },
        el("button", { type: "button", class: "btn-secondary small", "data-go-to": "overview", text: "Open the Database overview" })));
    }
  }
  if (!advanced) return;
  const wrap = document.getElementById("saved-connections-wrap");
  const list = document.getElementById("saved-connections-list");
  list.innerHTML = "";
  document.getElementById("connections-empty").classList.toggle("hidden", data.connections.length > 0 || access.canConnect === "true");
  if (!data.connections.length) {
    wrap.classList.add("hidden");
    return;
  }
  wrap.classList.remove("hidden");
  data.connections.forEach(c => {
    // switching: choosing another saved database makes it the active one for this session (Admin / SQL Expert)
    const active = String(window.DataPilotActiveConnection ?? "") === String(c.id);
    const connect = el("button", { type: "button", class: active ? "is-active" : "", disabled: active,
      "aria-current": active ? "true" : null, title: active ? "This database is connected now" : `Switch to ${c.name}`,
      onclick: () => connectWithSavedId(c.id) },
      el("span", { class: "saved-name", text: `${c.name} · ${c.db_type}` }),
      el("span", { class: "saved-state", text: active ? "Connected" : "Switch to this database" }));
    const remove = access.canConnect === "true" ? el("button", {
      type: "button", class: "del", "aria-label": `Delete ${c.name}`, text: "Delete",
      onclick: async () => {
        const resp = await apiFetch(`/api/connections/${c.id}`, { method: "DELETE" });
        const data = await resp.json();
        if (!data.ok) {
          const status = document.getElementById("connect-status");
          status.className = "status err";
          status.textContent = data.error || "Could not delete the connection.";
        } else {
          loadSavedConnections();
        }
      },
    }) : null;
    list.appendChild(el("div", { class: "saved-item" }, connect, remove));
  });
}

async function connectWithSavedId(connectionId, statusEl = document.getElementById("connect-status")) {
  statusEl.textContent = "Connecting...";
  statusEl.className = "status";
  try {
    const resp = await apiFetch("/api/connect", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ connection_id: connectionId }),
    });
    const data = await resp.json();
    if (!data.ok) throw new Error(data.error || "Connection failed.");
    window.DataPilotActiveConnection = connectionId;
    onConnected(data);
    if (!advanced) {
      statusEl.textContent = "Connected.";
      statusEl.className = "status ok";
    }
  } catch (err) {
    statusEl.textContent = err.message;
    statusEl.className = "status err";
  }
}

const chatConnection = document.getElementById("chat-saved-connection");
const chatConnectButton = document.getElementById("chat-connect-btn");
chatConnection?.addEventListener("change", () => { chatConnectButton.disabled = !chatConnection.value; });
chatConnectButton?.addEventListener("click", async () => {
  chatConnectButton.disabled = true;
  try {
    await connectWithSavedId(chatConnection.value, document.getElementById("chat-connect-status"));
  } finally {
    chatConnectButton.disabled = !chatConnection.value;
  }
});

document.getElementById("save-connection-toggle").addEventListener("change", (e) => {
  document.getElementById("save-connection-name").classList.toggle("hidden", !e.target.checked);
});

// The server renders navigation only for the workspace areas the account may access.
const navButtons = new Map(Array.from(document.querySelectorAll(".tab-btn"), btn => [btn.dataset.tab, btn]));
const defaultPage = access.defaultPage || "chat";
// Waiting screen (no database shared yet, no right to connect one): only the waiting page and the account page exist. The server
// enforces the same: every data API refuses without a database.
const WAITING_PAGES = new Set(["waiting", "account"]);
function showPage(page, updateHash = false) {
  if (access.waiting === "true" && !WAITING_PAGES.has(page)) page = "";
  if (!navButtons.has(page)) {
    page = defaultPage;
    if (location.hash && location.hash !== "#main-content") history.replaceState(null, "", location.pathname + location.search);
  }
  navButtons.forEach((button, key) => {
    button.classList.toggle("active", key === page);
    if (key === page) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  document.querySelectorAll(".tab-content").forEach(panel => panel.classList.toggle("active", panel.id === `tab-${page}`));
  const navButton = navButtons.get(page);
  document.getElementById("current-view").textContent = navButton.dataset.label || navButton.querySelector("span").textContent;
  if (updateHash) {
    const url = location.pathname + location.search + (page === defaultPage ? "" : `#${page}`);
    if (url !== location.pathname + location.search + location.hash) history.pushState(null, "", url);
    window.scrollTo(0, 0);
    document.getElementById("main-content").focus({ preventScroll: true });
  }
  profileMenu.open = false;
  setSidebar(false);
  document.dispatchEvent(new CustomEvent("workspace-page", { detail: page }));
}
navButtons.forEach((button, key) => button.addEventListener("click", () => showPage(key, true)));
document.addEventListener("click", event => {
  const button = event.target.closest("[data-go-to]");
  if (!button) return;
  showPage(button.dataset.goTo, true);
  if (button.dataset.goTo === "chat") chatInput.focus({ preventScroll: true });
});
window.addEventListener("hashchange", () => {
  if (location.hash !== "#main-content") showPage(location.hash.slice(1));
});

// ---------- Connection form ----------
const dbTypeEl = document.getElementById("db_type");
dbTypeEl.addEventListener("change", () => {
  const isSqlite = dbTypeEl.value === "sqlite";
  document.getElementById("sqlite-fields").classList.toggle("hidden", !isSqlite);
  document.getElementById("server-fields").classList.toggle("hidden", isSqlite);
  // engine-specific defaults (Phase 5.6 / 5.7); the user can still type any value
  const defaults = {postgresql: ["5432", "localhost", ""], mssql: ["", "SERVERNAME or host",
                    "SQL Server login (leave empty for Windows authentication, if the administrator enabled it)"],
                    mongodb: ["27017", "localhost", "optional: leave empty when the server has no access control"]};
  const d = defaults[dbTypeEl.value];
  if (d) {
    document.getElementById("port").placeholder = d[0] || "default";
    document.getElementById("host").placeholder = d[1];
    const hint = document.getElementById("username-hint");
    if (hint) hint.textContent = d[2] ? "(" + d[2] + ")" : "";
  }
});

// A SQLite connection needs the user's own file: the button stays disabled until one is chosen.
function sqliteFileMissing() {
  return dbTypeEl.value === "sqlite" && !document.getElementById("sqlite_file").files[0];
}
function updateConnectLabel() {
  const button = document.getElementById("connect-btn");
  button.disabled = sqliteFileMissing();
  button.title = button.disabled ? "Choose a SQLite file first" : "";
}
dbTypeEl.addEventListener("change", updateConnectLabel);
document.getElementById("sqlite_file").addEventListener("change", () => {
  // suggest a connection name from the file name (the person can change it)
  const f = document.getElementById("sqlite_file").files[0];
  const nameEl = document.getElementById("save-connection-name");
  if (f && (!nameEl.value.trim() || nameEl.dataset.auto === "1")) {
    nameEl.value = f.name.replace(/\.(db|sqlite3?|db3)$/i, "").replace(/[_-]+/g, " ").trim();
    nameEl.dataset.auto = "1";
  }
  updateConnectLabel();
});
document.getElementById("save-connection-name").addEventListener("input", (e) => { e.target.dataset.auto = "0"; });
updateConnectLabel();

document.getElementById("new-connection-fields").addEventListener("submit", async event => {
  event.preventDefault();
  const statusEl = document.getElementById("connect-status");
  const button = document.getElementById("connect-btn");
  if (button.disabled) return;
  if (sqliteFileMissing()) {
    statusEl.textContent = "Choose a SQLite file (.db, .sqlite or .sqlite3) to connect.";
    statusEl.className = "status err";
    return;
  }
  button.disabled = true;
  statusEl.textContent = "Connecting...";
  statusEl.className = "status";

  const dbType = dbTypeEl.value;
  const saveAs = document.getElementById("save-connection-toggle").checked
    ? (document.getElementById("save-connection-name").value.trim() || `${dbType} connection`)
    : "";

  let resp;
  try {
    if (dbType === "sqlite") {
      const fd = new FormData();
      fd.append("db_type", "sqlite");
      const fileInput = document.getElementById("sqlite_file");
      if (fileInput.files[0]) fd.append("sqlite_file", fileInput.files[0]);
      if (saveAs) fd.append("save_as", saveAs);
      resp = await apiFetch("/api/connect", { method: "POST", body: fd });
    } else {
      resp = await apiFetch("/api/connect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          db_type: dbType,
          host: document.getElementById("host").value,
          port: document.getElementById("port").value,
          database: document.getElementById("database").value,
          username: document.getElementById("username").value,
          password: document.getElementById("password").value,
          save_as: saveAs,
        }),
      });
    }
    const data = await resp.json();
    if (!data.ok) throw new Error(data.error || "Connection failed.");
    window.DataPilotActiveConnection = data.connection_id || (data.ok ? "current" : null);
    onConnected(data);
    loadSavedConnections();
  } catch (err) {
    statusEl.textContent = err.message;
    statusEl.className = "status err";
  } finally {
    updateConnectLabel();
  }
});

function showConnection(connected, data) {
  const workspaceStatus = document.getElementById("workspace-connection");
  const db = connected ? databaseLabel(data.dbms) : "";
  workspaceStatus.dataset.connected = String(connected);
  workspaceStatus.textContent = connected ? db + " connected" : "No database connected";
  const statusEl = document.getElementById("connect-status");
  statusEl.textContent = connected ? db + " connected. " + data.table_count + " tables available." : "";
  statusEl.className = connected ? "status ok" : "status";
  document.getElementById("connection-next").classList.toggle("hidden", !connected);
  document.getElementById("change-chat-db")?.classList.toggle("hidden", !connected);
  document.getElementById("chat-input-status").textContent = "";
  document.getElementById("schema-panel").classList.toggle("hidden", !connected);
  document.getElementById("schema-empty").classList.toggle("hidden", connected);
}

function databaseLabel(name) {
  const labels = { sqlite: "SQLite", postgresql: "PostgreSQL", mssql: "SQL Server", mongodb: "MongoDB", mysql: "MySQL", mariadb: "MariaDB" };
  return Object.hasOwn(labels, name) ? labels[name] : name;
}

function clearSchemaDetails() {
  state.schemaTypes = null;
  state.indexSummary = null;
  document.getElementById("schema-relationships").classList.add("hidden");
  document.getElementById("schema-relations-list").replaceChildren();
}

function onConnected(data) {
  state.connected = true;
  state.activeConversationId = data.conversation_id || state.activeConversationId;
  clearSchemaDetails();
  renderSchema(data.tables || []);
  startIndexPolling(data.index);
  showConnection(true, data);
  clearResults();
  resetChat();
  loadHistoryList();
  if (advanced) loadSavedConnections();              // the saved list marks the database that is now active
  window.dispatchEvent(new CustomEvent("datapilot:connection-changed"));
}

document.getElementById("disconnect-btn").addEventListener("click", async () => {
  const resp = await apiFetch("/api/disconnect", { method: "POST" });
  if (!resp.ok) return;
  state.connected = false;
  state.activeConversationId = null;
  stopIndexPolling();
  clearSchemaDetails();
  showConnection(false);
  clearResults();
  resetChat();
  window.DataPilotActiveConnection = null;
  if (advanced) loadSavedConnections();
  window.dispatchEvent(new CustomEvent("datapilot:connection-changed"));
});

function renderSchema(tables) {
  state.tables = tables;
  if (!advanced) return;
  const el = document.getElementById("schema-tree");
  const expanded = new Set(Array.from(el.querySelectorAll("details[open]"), source => source.dataset.table));
  el.replaceChildren();
  const meanings = state.indexSummary || {};
  tables.forEach(t => {
    const div = document.createElement("details");
    div.className = "schema-table";
    div.dataset.table = t.table;
    div.open = expanded.has(t.table);
    const info = meanings[t.table];
    const meaning = info && info.meaning
      ? `<div class="t-meaning${info.uncertain ? " uncertain" : ""}">${escapeHtml(info.meaning)} <span>(${info.source === "verified" ? "from database" : "inferred"})</span></div>`
      : "";
    div.innerHTML = `<summary><span class="t-name">${escapeHtml(t.table)}</span><span class="schema-count">${t.columns.length} columns</span></summary>${meaning}`;
    div.appendChild(makeSchemaColumns(t));
    el.appendChild(div);
  });
}

function makeSchemaColumns(table) {
  const types = state.schemaTypes?.get(table.table);
  return el("ul", { class: "t-cols" }, table.columns.map(column =>
    el("li", {}, el("span", { text: column }), types?.get(column) ? el("span", { class: "column-type", text: types.get(column) }) : null)));
}

let indexTimer = null;

function stopIndexPolling() {
  if (indexTimer) clearTimeout(indexTimer);
  indexTimer = null;
  state.indexSummary = null;
  document.getElementById("index-status").classList.add("hidden");
}

function renderIndexStatus(status) {
  const box = document.getElementById("index-status");
  const text = document.getElementById("index-state-text");
  const fill = document.getElementById("index-bar-fill");
  if (!status || status.state === "disabled" || status.state === "none") {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  box.dataset.state = status.state;
  const pct = Math.round((status.progress || 0) * 100);
  const r = status.readiness || null;
  // completion is not 100 % just because indexing finished: unclear table meanings and unconfirmed meanings are shown
  fill.style.width = (r ? Math.round(r.completion * 100) : (status.state === "ready" ? 100 : pct)) + "%";
  if (status.state === "running") {
    text.textContent = `Learning your database… ${pct}% ${status.message ? "· " + status.message : ""}`;
  } else if (status.state === "ready") {
    const understood = r && r.tables ? `${r.tables - (r.tables_unclear || 0)}/${r.tables} tables understood` : "";
    const confirmed = r && r.meanings_confirmed !== null ? `${r.meanings_confirmed} confirmed by people` : "";
    text.textContent = ["Ready", understood, confirmed, `${status.doc_count} knowledge items`,
                        status.degraded ? "local embeddings" : ""].filter(Boolean).join(" · ");
  } else if (status.state === "stale") {
    text.textContent = "Schema changed — re-index needed";
  } else if (status.state === "failed") {
    text.textContent = `Indexing failed: ${status.error || "unknown error"}`;
  } else {
    text.textContent = status.error || "Semantic index unavailable";
  }
}

async function loadIndexSummary() {
  const resp = await apiFetch("/api/index/summary");
  const data = await resp.json();
  if (data.ok) {
    state.indexSummary = data.tables;
    renderSchema(state.tables || []);
    if (document.getElementById("tab-schema").classList.contains("active")) window.DPManage?.loadSchemaDetails();
  }
}

async function pollIndex() {
  try {
    const resp = await apiFetch("/api/index/status");
    const data = await resp.json();
    if (!data.ok) return;
    renderIndexStatus(data.index);
    if (data.index.state === "running" || data.index.state === "stale") {
      indexTimer = setTimeout(pollIndex, 1500);
    } else {
      indexTimer = null;
      if (data.index.state === "ready") loadIndexSummary();
    }
  } catch (err) {
    indexTimer = null;
  }
}

function startIndexPolling(initial) {
  if (!advanced) return;
  if (indexTimer) clearTimeout(indexTimer);
  state.indexSummary = null;
  renderIndexStatus(initial);
  pollIndex();
}

document.getElementById("reindex-btn").addEventListener("click", async () => {
  const resp = await apiFetch("/api/index/refresh", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ force: true }),
  });
  const data = await resp.json();
  if (data.ok) startIndexPolling(data.index);
  else addBubble("error", data.error);
});

// ---------- Chat ----------
function sharedConnectionHelp() {
  if (state.hasSharedConnection === false && state.viewOnlyDatabases?.length) {
    const names = state.viewOnlyDatabases.map(n => `"${n}"`).join(", ");
    return `You can read the Database overview of ${names}, but your account cannot ask questions. Ask a SQL Expert or Admin to check your account type.`;
  }
  if (state.hasSharedConnection === false) return "No databases are shared with you yet. Ask your administrator for access.";
  return "Choose a shared database above, or resume a conversation from your history.";
}

function resetChat() {
  const empty = chatEmpty.cloneNode(true);
  if (state.connected) {
    empty.querySelector("h2").textContent = "Ready for your question";
    empty.querySelector("p").textContent = "Ask in plain language and inspect the SQL behind each answer.";
    empty.querySelector("button")?.remove();
  } else {
    empty.querySelector("#chat-connection-help")?.replaceChildren(sharedConnectionHelp());
  }
  chatLog.replaceChildren(empty);
}

// While an answer is being rendered, its pieces (text, preview, chart, SQL, notes, feedback) go into one answer card instead of
// separate chat bubbles. chatTarget is that card's body; null means the chat log itself.
let chatTarget = null;

function appendToChat(node) {
  (chatTarget || chatLog).appendChild(node);
  document.getElementById("chat-empty")?.remove();
  if (!chatTarget) chatLog.scrollTop = chatLog.scrollHeight;
}

function addBubble(role, text, meta) {
  const wrap = document.createElement("div");
  wrap.className = `msg ${role}`;
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  if (role === "assistant") {
    const answer = document.createElement("div");
    answer.className = "answer-text";
    answer.innerHTML = mdToHtml(text);
    bubble.appendChild(answer);
  } else {
    bubble.textContent = text;
  }
  if (meta) {
    const m = document.createElement("span");
    m.className = "meta";
    m.textContent = meta;
    bubble.appendChild(m);
  }
  wrap.appendChild(bubble);
  appendToChat(wrap);
}

function formatDuration(ms) {
  if (ms == null || !Number.isFinite(ms)) return "";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(ms < 10000 ? 1 : 0)} s`;
  const m = Math.floor(ms / 60000), s = Math.round((ms % 60000) / 1000);
  return `${m} min ${s} s`;
}

// One answer = one card: header (label and time taken), body (answer, preview, chart, SQL, notes), footer (feedback).
function answerCard({ label = "Answer", elapsedMs = null, detail = "" } = {}) {
  const head = el("div", { class: "answer-head" },
    el("span", { class: "answer-badge" }, iconEl("spark"), el("span", { text: label })));
  if (elapsedMs != null) {
    head.appendChild(el("span", { class: "answer-time", title: detail || "Time from sending the question to receiving the answer" },
      iconEl("clock"), el("span", { text: `Answered in ${formatDuration(elapsedMs)}` })));
  }
  const body = el("div", { class: "answer-body" });
  const card = el("article", { class: "msg assistant answer-card", "aria-label": label }, head, body);
  appendToChat(card);
  return { card, body };
}

function withCard(target, render) {
  const previous = chatTarget;
  chatTarget = target;
  try { render(); } finally { chatTarget = previous; }
}

// Notes about how the question was read. In a multi-part answer the same note often applies to every part; it is listed once with
// the parts it applies to ("Parts 1 and 2: ...") instead of being repeated.
// A note that lists quoted terms ("Not defined in this database: 'a', 'b'. ...") counts as the same note whatever the order of
// the terms; the merged note lists every term once.
function noteKey(text) {
  const m = /^([^']*?)((?:'[^']+'(?:, )?)+)([\s\S]*)$/.exec(text);
  if (!m) return { key: text, head: text, terms: null, tail: "" };
  return { key: m[1] + "\u0000" + m[3], head: m[1], terms: m[2].match(/'[^']+'/g), tail: m[3] };
}

function groupNotes(warnings) {
  const order = [], byKey = new Map();
  (warnings || []).forEach(w => {
    const m = /^Part (\d+): ([\s\S]*)$/.exec(w);
    const text = (m ? m[2] : w).trim(), part = m ? Number(m[1]) : null;
    const k = noteKey(text);
    if (!byKey.has(k.key)) { byKey.set(k.key, { parts: new Set(), terms: [], k }); order.push(k.key); }
    const entry = byKey.get(k.key);
    if (part !== null) entry.parts.add(part);
    (k.terms || []).forEach(t => { if (!entry.terms.includes(t)) entry.terms.push(t); });
  });
  return order.map(key => {
    const { parts: partSet, terms, k } = byKey.get(key);
    const text = k.terms ? k.head + terms.join(", ") + k.tail : k.head;
    const parts = [...partSet].sort((a, b) => a - b);
    if (!parts.length) return { text, scope: "" };
    const list = parts.length === 1 ? String(parts[0]) : parts.slice(0, -1).join(", ") + " and " + parts[parts.length - 1];
    return { text, scope: parts.length === 1 ? `Part ${list}` : `Parts ${list}` };
  });
}

function addNotes(warnings) {
  const notes = groupNotes(warnings);
  if (!notes.length) return;
  const list = el("ul", { class: "ai-notes-list" }, notes.map(n => el("li", {},
    n.scope ? el("span", { class: "note-scope", text: n.scope }) : null, el("span", { text: n.text }))));
  const details = el("details", { class: "ai-notes" },
    el("summary", {}, iconEl("note"), el("span", { class: "ai-notes-title", text: "AI notes" }),
      el("span", { class: "ai-notes-count", text: String(notes.length) }),
      el("span", { class: "ai-notes-hint", text: "How the question was interpreted" })),
    list);
  appendToChat(el("div", { class: "msg warn notes" }, details));
}

const WRONG_KINDS = [
  ["", "What was wrong? (choose one)"], ["wrong_table", "It used the wrong table"], ["wrong_column", "It used the wrong column"],
  ["wrong_filter", "The filter or period was wrong"], ["wrong_aggregation", "The calculation or grouping was wrong"],
  ["wrong_join", "Tables were joined incorrectly"], ["misunderstood", "It misunderstood the question"], ["other", "Something else"],
];

function el(tag, attrs, ...children) {
  const e = document.createElement(tag);
  Object.entries(attrs || {}).forEach(([k, v]) => {
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v !== false && v !== null && v !== undefined) e.setAttribute(k, v === true ? "" : v);
  });
  children.flat().forEach(c => c !== null && c !== undefined && e.appendChild(typeof c === "string" ? document.createTextNode(c) : c));
  return e;
}

async function postJson(url, body) {
  const r = await apiFetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  let data = {};
  try { data = await r.json(); } catch (_e) { data = { ok: false, error: `Request failed (HTTP ${r.status})` }; }
  return { status: r.status, data };
}

const RATINGS = [["correct", "Correct", "check"], ["partial", "Partially correct", "partial"], ["incorrect", "Incorrect", "cross"]];

// Rating an answer. The rating can be changed (the earlier one is replaced, only the latest counts) or undone, as long as nobody
// has confirmed or rejected it yet; the server enforces that.
function addFeedbackControls(question, sql) {
  if (access.canFeedback !== "true") return;
  const wrap = el("div", { class: "msg assistant feedback" });
  const status = el("span", { class: "meta fb-status", role: "status" });
  const choices = el("div", { class: "fb-choices", role: "group", "aria-label": "Rate this answer" });
  const undoBtn = el("button", { type: "button", class: "fb-undo hidden", title: "Remove your rating" }, iconEl("undo"), el("span", { text: "Undo" }));
  const bar = el("div", { class: "feedback-bar" }, el("span", { class: "meta fb-label", text: "Was this answer right?" }), choices, undoBtn);
  const kind = el("select", { class: "fb-kind", "aria-label": "What was wrong?" }, WRONG_KINDS.map(([v, l]) => el("option", { value: v, text: l })));
  const comment = el("textarea", { rows: "2", "aria-label": "Describe the correction", placeholder: "Describe what the answer should have included." });
  const corrected = el("textarea", { rows: "3", class: "mono", "aria-label": "Corrected SQL (optional)", placeholder: "Corrected SQL (optional)" });
  const send = el("button", { type: "button", class: "btn-primary small", text: "Send feedback" });
  const cancel = el("button", { type: "button", class: "btn-secondary small", text: "Cancel" });
  const formTitle = el("div", { class: "fb-form-title" });
  const form = el("div", { class: "feedback-form hidden" }, formTitle, kind, comment, corrected, el("div", { class: "fb-form-actions" }, send, cancel));
  const proposal = el("div", { class: "proposal-result hidden" });
  let current = null;        // the saved rating: { id, rating }
  let pendingRating = "";
  const buttons = {};

  function paint() {
    Object.entries(buttons).forEach(([r, b]) => {
      const on = !!current && current.rating === r;
      b.classList.toggle("selected", on);
      b.setAttribute("aria-pressed", String(on));
    });
    undoBtn.classList.toggle("hidden", !current);
    wrap.classList.toggle("rated", !!current);
  }

  function showProposal(fb, rated, interp) {
    proposal.innerHTML = "";
    proposal.classList.remove("hidden");
    const useSql = (fb.corrected_sql || (rated === "correct" ? fb.sql_text : "") || "").trim();
    const causes = ((fb.analysis || {}).causes || []).map(c => el("li", { text: c.detail }));
    const understood = !useSql && interp && interp.kind && interp.kind !== "unsupported";
    if (rated === "correct" && !fb.corrected_sql && access.canVerify !== "true") { proposal.classList.add("hidden"); return; }
    proposal.appendChild(el("div", { class: "proposal-title", text: useSql ? "Proposed correction" : understood ? "How your correction was understood" : "Feedback recorded" }));
    if (fb.category && !understood) proposal.appendChild(el("div", { class: "meta", text: `Likely cause: ${String(fb.category).replace(/_/g, " ")}` }));
    if (causes.length) proposal.appendChild(el("ul", { class: "proposal-causes" }, causes));
    if (!useSql) {
      if (understood) {
        const what = interp.kind === "column_meaning"
          ? `${interp.name} means "${interp.definition}"${interp.replaces ? ` (not "${interp.replaces}")` : ""}`
          : [interp.include_values && interp.include_values.length ? `count only ${interp.include_values.join(", ")}` : "",
             interp.exclude_values && interp.exclude_values.length ? `leave out ${interp.exclude_values.join(", ")}` : ""].filter(Boolean).join("; ")
            + (interp.column ? ` (found in ${interp.column})` : "");
        proposal.appendChild(el("div", { class: "proposal-understood", text: what }));
        if ((interp.evidence || []).length) proposal.appendChild(el("ul", { class: "proposal-causes" }, interp.evidence.map(e => el("li", { text: e }))));
        proposal.appendChild(el("div", { class: "meta", text: interp.proposed_rule
          ? "Saved as a proposed rule for your organisation. It is applied to answers only after a data owner or administrator confirms it (Business rules)."
          : "Not saved - it could not be stored as a proposal." }));
        return;
      }
      proposal.appendChild(el("div", { class: "meta", text: (interp && interp.reason ? `Could not turn this into a rule automatically: ${interp.reason}. ` : "")
        + "It stays as feedback for review; nothing is learned automatically." }));
      return;
    }
    if (access.canVerify !== "true") {
      proposal.classList.add("hidden");
      return;
    }
    const dialog = el("dialog", { class: "feedback-proposal", "aria-label": "Verify corrected SQL" });
    const code = el("pre", { class: "sql-box" });
    highlightSql(code, useSql);
    const scope = el("select", { class: "fb-scope", "aria-label": "Verification scope" }, [["user", "Use it for my questions"], ["database", "For everyone on this saved connection"],
      ["tenant", "For my whole organisation"]].map(([v, l]) => el("option", { value: v, text: l })));
    const confirmBtn = el("button", { type: "button", class: "btn-primary small", text: "Confirm as verified" });
    const discard = el("button", { type: "button", class: "btn-secondary small", text: "Discard" });
    const out = el("div", { class: "status", role: "status" });
    const close = el("button", { type: "button", class: "btn-secondary small", text: "Close", onclick: () => dialog.close() });
    dialog.append(el("h2", { text: "Verify corrected SQL" }), code,
      el("div", { class: "proposal-actions" }, scope, confirmBtn, discard, close), out);
    wrap.appendChild(dialog);
    proposal.appendChild(el("button", { type: "button", class: "btn-secondary small", text: "Review correction", onclick: () => dialog.showModal() }));
    dialog.showModal();
    discard.addEventListener("click", async () => {
      const { data } = await postJson(`/api/feedback/${fb.id}/reject`, {});
      if (!data.ok) { out.textContent = data.error || "Could not discard the correction."; return; }
      dialog.close();
      proposal.classList.add("hidden");
      status.textContent = "Discarded - nothing was learned.";
      current = null;          // a reviewed rating can no longer be changed or undone here
      undoBtn.classList.add("hidden");
    });
    confirmBtn.addEventListener("click", async () => {
      confirmBtn.disabled = true;
      let res = await postJson(`/api/feedback/${fb.id}/confirm`, { scope: scope.value });
      if (res.status === 409 && res.data.conflict && confirm("A different confirmed correction already exists for this question. Replace it?")) {
        res = await postJson(`/api/feedback/${fb.id}/confirm`, { scope: scope.value, replace_conflict: true });
      }
      if (res.status === 202) status.textContent = "Submitted for independent approval.";
      else if (res.data.ok) status.textContent = `Saved as verified knowledge (version ${res.data.memory.version}). Similar questions will reuse it.`;
      else { out.textContent = res.data.error || "Could not save."; confirmBtn.disabled = false; return; }
      dialog.close();
      proposal.classList.add("hidden");
      undoBtn.classList.add("hidden");
      Object.values(buttons).forEach(b => (b.disabled = true));
      if (window.DPManage) window.DPManage.refreshApprovalsCount();
    });
  }

  async function submit(rating) {
    const body = { question, sql, rating, comment: rating === "correct" ? "" : comment.value,
                   corrected_sql: rating === "correct" ? "" : corrected.value.trim(), category: rating === "correct" ? "" : kind.value };
    if (current) body.replaces = current.id;
    Object.values(buttons).forEach(b => (b.disabled = true));
    send.disabled = true;
    const { data } = await postJson("/api/feedback", body);
    Object.values(buttons).forEach(b => (b.disabled = false));
    send.disabled = false;
    if (!data.ok) { status.textContent = data.error || "The feedback could not be saved."; return; }
    const changed = !!current;
    current = { id: data.feedback.id, rating };
    form.classList.add("hidden");
    paint();
    const label = RATINGS.find(([r]) => r === rating)[1];
    status.textContent = changed ? `Changed to “${label}”. Only your latest rating counts.` : "Thanks - feedback recorded.";
    toast(changed ? `Rating changed to “${label}”.` : "Thanks - feedback recorded.", { action: "Undo", onAction: undo });
    showProposal(data.feedback, rating, data.interpretation);
  }

  async function undo() {
    if (!current) return;
    const { data } = await postJson(`/api/feedback/${current.id}/withdraw`, {});
    if (!data.ok) { status.textContent = data.error || "This rating can no longer be undone."; return; }
    current = null;
    proposal.classList.add("hidden");
    proposal.innerHTML = "";
    form.classList.add("hidden");
    paint();
    status.textContent = "Rating removed.";
  }

  RATINGS.forEach(([r, label, icon]) => {
    const b = el("button", { type: "button", class: "fb-choice fb-" + r, "aria-pressed": "false" }, iconEl(icon), el("span", { text: label }));
    b.addEventListener("click", () => {
      if (current && current.rating === r) return;
      if (r === "correct") return submit(r);
      pendingRating = r;
      formTitle.textContent = r === "partial" ? "What was missing or not quite right?" : "What was wrong?";
      form.classList.remove("hidden");
      comment.focus();
    });
    buttons[r] = b;
    choices.appendChild(b);
  });
  undoBtn.addEventListener("click", undo);
  send.addEventListener("click", () => submit(pendingRating));
  cancel.addEventListener("click", () => form.classList.add("hidden"));
  wrap.append(bar, status, form, proposal);
  appendToChat(wrap);
}

const chatInput = document.getElementById("chat-input");

function autoResizeChatInput() {
  chatInput.style.height = "auto";
  chatInput.style.height = Math.min(chatInput.scrollHeight, 200) + "px";
}
chatInput.addEventListener("input", autoResizeChatInput);
chatInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    document.getElementById("chat-form").requestSubmit();
  }
});

function rowsLabel(r) {
  if (r.truncated && r.total_rows != null) return `first ${r.row_count} of ${r.total_rows} rows`;
  return `${r.row_count} row${r.row_count === 1 ? "" : "s"}${r.truncated ? " (truncated)" : ""}`;
}


document.getElementById("chat-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!state.connected) {
    const status = document.getElementById("chat-input-status");
    status.textContent = advanced ? "Choose a database before sending a question." : sharedConnectionHelp();
    return;
  }
  const input = chatInput;
  const sendButton = e.currentTarget.querySelector("button[type=submit]");
  const question = input.value.trim();
  if (!question || sendButton.disabled) return;
  sendButton.disabled = true;
  addBubble("user", question);
  const questionMessage = chatLog.lastElementChild;
  const conversation = state.activeConversationId;
  input.value = "";
  autoResizeChatInput();

  const started = performance.now();
  const pending = el("div", { class: "msg assistant", role: "status" },
    el("div", { class: "bubble reply-loading" },
      el("span", { class: "loading-mark", "aria-hidden": "true" }, el("i"), el("i"), el("i")), "Preparing your answer…"));
  chatLog.appendChild(pending);
  chatLog.scrollTop = chatLog.scrollHeight;

  try {
    const resp = await apiFetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: question }),
    });
    const data = await resp.json();
    const elapsed = performance.now() - started;
    pending.remove();
    if (conversation !== state.activeConversationId) return;
    if (data.conversation_id) state.activeConversationId = data.conversation_id;
    loadHistoryList();

    if (!data.ok) {
      addBubble("error", data.error);
      if (data.sql) addSqlDisclosure(data.sql, null);   // technical detail stays one click away, not in the employee's answer
      if (resp.status === 409) startIndexPolling();
      return;
    }

    if (data.clarification) {
      const { body } = answerCard({ label: "Needs clarification", elapsedMs: elapsed });
      withCard(body, () => {
        addBubble("assistant", data.clarification);
        addNotes(data.warnings);
      });
      return;
    }

    latestResult = data;
    const multi = data.parts && data.parts.length;
    const server = data.execution_time_ms != null ? `The query itself ran in ${formatDuration(data.execution_time_ms)}.` : "";
    const { body } = answerCard({ label: multi ? `Answer in ${data.parts.length} parts` : "Answer", elapsedMs: elapsed,
                                  detail: `Total time from sending the question to the answer. ${server}`.trim() });
    withCard(body, () => {
      if (multi) {
        addPartBubbles(data.parts);
      } else {
        addBubble("assistant", data.narration || data.summary,
                  data.source === "catalog" ? "From the database catalog" : `${rowsLabel(data)} · query ${formatDuration(data.execution_time_ms)}`);
        if (data.summary && data.narration && data.summary.trim() !== data.narration.trim()) {
          body.lastElementChild.querySelector(".bubble").appendChild(el("details", { class: "answer-details" },
            el("summary", { text: "Computed summary" }), el("p", { text: data.summary })));
        }
        addResultPreview(data);
        if (data.chart) addChartBubble(data.chart);
      }
      if (data.rag && data.rag.learned && data.rag.learned.length) {
        const why = (data.rag.learned_explanation || []).map(x => x.summary || x.subject || "").filter(Boolean).join("; ");
        addBubble("info", "Reused knowledge you or your team confirmed earlier" + (why ? `: ${why}` : "."), "Confirmed knowledge");
      }
      if (!multi) addSqlDisclosure(data.sql, data.rag);
      addNotes(data.warnings);
      addFeedbackControls(question, data.sql);
    });
    if (data.rag && data.rag.index_state && data.rag.index_state !== "ready" && !indexTimer) startIndexPolling();
    setResults(data);
    resetAnalysis();
    const firstAnswer = questionMessage.nextElementSibling;
    if (firstAnswer) {
      chatLog.scrollTop += firstAnswer.getBoundingClientRect().top - chatLog.getBoundingClientRect().top - 8;
    }
  } catch (err) {
    addBubble("error", "Request failed: " + err.message);
  } finally {
    pending.remove();
    sendButton.disabled = false;
  }
});

// A question that asked for several separate results: one section per part, each with its own answer, table and SQL.
// "Open results" loads that part.
function addPartBubbles(parts) {
  const primary = parts.findIndex(part => part.status === "ok");
  addBubble("assistant", `This question asks for ${parts.length} separate results, so each one was answered on its own.`);
  parts.forEach((p, i) => {
    const ok = p.status === "ok";
    const section = el("section", { class: "answer-part" + (ok ? "" : " failed"), "aria-label": `Part ${i + 1}` },
      el("div", { class: "part-head" }, el("span", { class: "part-num", text: String(i + 1) }), el("span", { class: "part-q", text: p.question })));
    appendToChat(section);
    withCard(section, () => {
      addBubble(ok ? "assistant" : "error", ok ? (p.narration || p.summary) : (p.clarification || p.error),
                ok ? `${rowsLabel(p)} · query ${formatDuration(p.execution_time_ms)}` : "Not answered");
      if (!ok) return;
      addResultPreview(i === primary ? latestResult : p);
      if (p.chart) addChartBubble(p.chart);
      addSqlDisclosure(p.sql, null);
    });
  });
}

function addSqlDisclosure(sql, rag) {
  if (!sql) return;
  const used = rag && rag.used ? [...(rag.tables || []), ...(rag.connectors || []).filter(t => !(rag.tables || []).includes(t))] : [];
  const code = el("pre", { class: "sql-box" });
  highlightSql(code, sql);
  const copy = el("button", { type: "button", class: "sql-copy", title: "Copy SQL", "aria-label": "Copy SQL" }, iconEl("copy"), el("span", { text: "Copy" }));
  copy.addEventListener("click", async e => {
    e.preventDefault();
    try { await navigator.clipboard.writeText(sql); toast("SQL copied."); } catch (_e) { toast("Copy is not available in this browser.", { kind: "error" }); }
  });
  const d = el("details", { class: "sql-disclosure" }, el("summary", { text: "Generated SQL" }),
    el("div", { class: "sql-wrap" }, copy, code),
    used.length ? el("div", { class: "meta context-tables", text: "Context tables: " + used.join(", ") }) : null);
  appendToChat(el("div", { class: "msg assistant" }, d));
}

function highlightSql(target, sql = "") {
  const tokens = /(--[^\n]*|\/\*[\s\S]*?\*\/)|('(?:''|[^'])*')|("(?:[^"]|"")*"|`[^`]*`|\[[^\]]*\])|\b(SELECT|WITH|AS|DISTINCT|FROM|JOIN|LEFT|RIGHT|INNER|OUTER|ON|WHERE|AND|OR|NOT|NULL|IN|LIKE|IS|GROUP BY|ORDER BY|HAVING|LIMIT|OFFSET|ASC|DESC|UNION|ALL|CASE|WHEN|THEN|ELSE|END|COUNT|SUM|AVG|MIN|MAX)\b|\b(\d+(?:\.\d+)?)\b/gi;
  target.replaceChildren();
  let end = 0;
  for (const match of (sql || "").matchAll(tokens)) {
    target.append(sql.slice(end, match.index));
    const kind = match[1] ? "comment" : match[2] ? "string" : match[4] ? "keyword" : match[5] ? "number" : null;
    target.append(kind ? el("span", { class: "sql-" + kind, text: match[0] }) : match[0]);
    end = match.index + match[0].length;
  }
  target.append((sql || "").slice(end));
}

function addResultPreview(result) {
  const { columns, rows } = result;
  if (!columns?.length || !rows?.length) return;
  const preview = rows.slice(0, 5);
  const table = el("table", {},
    el("thead", {}, el("tr", {}, columns.map(col => el("th", { scope: "col", text: col, class: numericColumn(preview, col) ? "num" : "" })))),
    el("tbody", {}, preview.map(row => el("tr", {}, columns.map(col => el("td", { text: displayValue(row[col]), class: typeof row[col] === "number" ? "num" : "" }))))));
  const open = el("button", { type: "button", class: "btn-secondary small", text: "Open results", onclick: () => {
    setResults(result);
    showPage("results", true);
  } });
  const panel = el("div", { class: "result-preview" },
    el("div", { class: "result-preview-head" }, el("span", { class: "meta", text: "Preview · " + preview.length + " of " + rows.length + " rows" }), open),
    el("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": "Result preview" }, table));
  appendToChat(el("div", { class: "msg assistant" }, panel));
}

function addChartBubble(cfg) {
  const wrap = document.createElement("div");
  wrap.className = "msg assistant";
  const card = document.createElement("div");
  card.className = "bubble chart-bubble";
  const h = document.createElement("div");
  h.className = "chart-title";
  h.textContent = cfg.title;
  const body = document.createElement("div");
  body.className = "mc-container";
  card.appendChild(h);
  card.appendChild(body);
  wrap.appendChild(card);
  appendToChat(wrap);
  MiniCharts.render(body, cfg);
}

// ---------- Results table ----------
function setResults(result) {
  const { columns = [], rows = [], sql = "" } = result || {};
  state.columns = columns;
  state.rows = rows;
  state.filteredRows = state.rows.slice();
  state.sortCol = null;
  state.sortDir = 1;
  state.page = 1;
  const search = document.getElementById("results-search");
  search.value = "";
  search.disabled = !columns.length;
  document.getElementById("export-actions").classList.toggle("hidden", !result || result !== latestResult || access.canExport !== "true");
  document.getElementById("previous-result").classList.toggle("hidden", !result || result === latestResult);
  const disclosure = document.getElementById("results-sql");
  disclosure.hidden = !sql;
  disclosure.open = false;
  highlightSql(document.getElementById("sql-box"), sql);
  renderResultsTable();
}

function clearResults() {
  latestResult = null;
  setResults(null);
  resetAnalysis();
}

function resetAnalysis() {
  for (const [page, button] of [["dashboard", "generate-dashboard-btn"], ["insights", "generate-insights-btn"]]) {
    document.getElementById(page + "-empty").hidden = !!latestResult;
    const status = document.getElementById(page + "-status");
    // with a result ready but nothing generated yet, the page says what to do instead of staying blank
    status.hidden = !latestResult;
    status.className = "manage-empty";
    status.textContent = latestResult ? `Your latest result is ready. Choose ${page === "dashboard" ? "Generate dashboard" : "Analyze data"} to analyse it.` : "";
    document.getElementById(button).disabled = !latestResult;
  }
  for (const id of ["kpi-cards", "charts-grid", "insights-commentary", "insights-stats"]) {
    document.getElementById(id).replaceChildren();
  }
}

document.getElementById("latest-results-btn").addEventListener("click", () => {
  setResults(latestResult);
  document.getElementById("results-heading").focus();
});

document.getElementById("results-search").addEventListener("input", (e) => {
  const q = e.target.value.toLowerCase();
  state.filteredRows = state.rows.filter(r =>
    Object.values(r).some(v => String(v ?? "").toLowerCase().includes(q))
  );
  state.sortCol = null;
  state.page = 1;
  renderResultsTable();
});

function renderResultsTable() {
  const thead = document.querySelector("#results-table thead tr");
  const tbody = document.querySelector("#results-table tbody");
  thead.innerHTML = "";
  tbody.innerHTML = "";
  const hasResults = state.columns.length > 0;
  document.getElementById("results-data").classList.toggle("hidden", !hasResults);
  const empty = document.getElementById("results-empty");
  empty.classList.toggle("hidden", hasResults && state.filteredRows.length > 0);
  document.getElementById("results-open-chat").hidden = hasResults;
  document.getElementById("results-empty-text").textContent = !hasResults ? "Ask a question in Chat to see the results here."
    : state.rows.length ? "No rows match your search." : "This query returned no rows.";

  state.columns.forEach(col => {
    const th = document.createElement("th");
    th.scope = "col";
    if (numericColumn(state.rows, col)) th.className = "num";
    th.setAttribute("aria-sort", state.sortCol === col ? (state.sortDir === 1 ? "ascending" : "descending") : "none");
    const button = el("button", { type: "button", class: "table-sort" }, col,
      el("span", { text: state.sortCol === col ? (state.sortDir === 1 ? "↑" : "↓") : "↕", "aria-hidden": "true" }));
    button.addEventListener("click", () => {
      state.sortDir = state.sortCol === col ? -state.sortDir : 1;
      state.sortCol = col;
      state.filteredRows.sort((a, b) => {
        const av = a[col], bv = b[col];
        if (av === bv) return 0;
        if (av === null) return 1;
        if (bv === null) return -1;
        return (av > bv ? 1 : -1) * state.sortDir;
      });
      state.page = 1;
      renderResultsTable();
      document.querySelectorAll("#results-table .table-sort")[state.columns.indexOf(col)]?.focus();
    });
    th.appendChild(button);
    thead.appendChild(th);
  });

  const start = (state.page - 1) * state.pageSize;
  const pageRows = state.filteredRows.slice(start, start + state.pageSize);
  pageRows.forEach(row => {
    const tr = document.createElement("tr");
    state.columns.forEach(col => {
      const td = document.createElement("td");
      td.textContent = displayValue(row[col]);
      if (typeof row[col] === "number") td.className = "num";
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });

  const meta = document.getElementById("results-meta");
  meta.classList.remove("error-text");
  meta.textContent = pageRows.length ? `Rows ${start + 1}–${start + pageRows.length} of ${state.filteredRows.length}` : "";

  renderPagination();
}

function renderPagination() {
  const totalPages = Math.max(1, Math.ceil(state.filteredRows.length / state.pageSize));
  const el = document.getElementById("results-pagination");
  el.innerHTML = "";
  if (totalPages === 1) return;
  const pages = totalPages <= 8 ? Array.from({ length: totalPages }, (_, i) => i + 1)
    : [...new Set([1, state.page - 1, state.page, state.page + 1, totalPages])].filter(p => p > 0 && p <= totalPages);
  let last = 0;
  for (const p of pages) {
    if (last && p - last > 1) el.append("…");
    last = p;
    const btn = document.createElement("button");
    btn.textContent = p;
    btn.setAttribute("aria-label", "Page " + p);
    if (p === state.page) {
      btn.classList.add("active");
      btn.setAttribute("aria-current", "page");
    }
    btn.addEventListener("click", () => {
      state.page = p;
      renderResultsTable();
      document.querySelector("#results-pagination button[aria-current]")?.focus();
    });
    el.appendChild(btn);
  }
}

// ---------- Export ----------
["csv", "xlsx", "pdf"].forEach(fmt => {
  document.getElementById(`export-${fmt}`).addEventListener("click", async () => {
    const meta = document.getElementById("results-meta");
    try {
      const resp = await apiFetch(`/api/export/${fmt}`);
      if (!resp.ok) {
        let msg = `Export failed (HTTP ${resp.status}).`;
        try { msg = (await resp.json()).error || msg; } catch (e) { /* not JSON */ }
        meta.textContent = msg;
        meta.classList.add("error-text");
        return;
      }
      const blob = await resp.blob();
      const name = (resp.headers.get("Content-Disposition") || "").match(/filename="?([^";]+)"?/);
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = name ? name[1] : `query_results.${fmt}`;
      document.body.appendChild(a);
      a.click();
      setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
      meta.classList.remove("error-text");
    } catch (err) {
      meta.textContent = "Export failed: " + err.message;
      meta.classList.add("error-text");
    }
  });
});

// ---------- Dashboard ----------
function loadAnalysis(buttonId, statusId, url, pendingText, render) {
  const button = document.getElementById(buttonId);
  const status = document.getElementById(statusId);
  button.addEventListener("click", async () => {
    const source = latestResult;
    button.disabled = true;
    status.hidden = false;
    status.className = "manage-empty";
    status.textContent = pendingText;
    try {
      const data = await (await apiFetch(url)).json();
      if (latestResult !== source) return;
      if (!data.ok) throw new Error(data.error || "This request could not be completed.");
      render(data);
      status.hidden = true;
    } catch (err) {
      if (latestResult !== source) return;
      status.className = "status err";
      status.textContent = err.message;
    } finally {
      if (latestResult === source) button.disabled = false;
    }
  });
}

loadAnalysis("generate-dashboard-btn", "dashboard-status", "/api/dashboard", "Preparing dashboard…", data => {
  renderKPIs(data.kpis);
  renderCharts(data.charts);
});

function renderKPIs(kpis) {
  const el = document.getElementById("kpi-cards");
  el.innerHTML = "";
  kpis.forEach(k => {
    const div = document.createElement("div");
    div.className = "kpi-card";
    div.innerHTML = `<div class="v">${escapeHtml(k.value)}</div><div class="l">${escapeHtml(k.label)}</div>`;
    el.appendChild(div);
  });
}

function renderCharts(charts) {
  const grid = document.getElementById("charts-grid");
  grid.innerHTML = "";
  const focus = charts.findIndex(chart => chart.type === "line" || chart.datasets?.[0]?.label?.startsWith("Avg "));
  const displayed = focus > 0 ? [charts[focus], ...charts.filter((_, index) => index !== focus)] : charts;

  displayed.forEach((cfg, i) => {
    const card = document.createElement("div");
    card.className = "chart-card";
    const h3 = document.createElement("h3");
    h3.textContent = cfg.title.replace(/^Count by /, "Result rows by ");
    const body = document.createElement("div");
    body.className = "mc-container";
    body.id = `chart-${i}`;
    card.appendChild(h3);
    card.appendChild(body);
    grid.appendChild(card);
    MiniCharts.render(body, cfg);
  });
}

// ---------- Insights ----------
function escapeHtml(s) {
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function inlineMd(s) {
  return s.split(/(`[^`]+`)/g).map((piece, index) => index % 2
    ? "<code>" + escapeHtml(piece.slice(1, -1)) + "</code>"
    : escapeHtml(piece).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|[^*])\*(?!\*)(.+?)\*(?!\*)/g, "$1<em>$2</em>")).join("");
}

// Render supported Markdown with escaped text and fixed tags. Model output never supplies HTML or URLs.
function mdToHtml(md) {
  const lines = String(md || "").split("\n");
  let html = "";
  let list = "";
  const closeList = () => { if (list) { html += "</" + list + ">"; list = ""; } };
  const cells = line => line.trim().replace(/^\||\|$/g, "").split("|").map(cell => inlineMd(cell.trim()));

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) { closeList(); continue; }
    if (line.startsWith("```")) {
      closeList();
      const code = [];
      while (++i < lines.length && !lines[i].trim().startsWith("```")) code.push(lines[i]);
      html += "<pre><code>" + escapeHtml(code.join("\n")) + "</code></pre>";
      continue;
    }
    if (line.includes("|") && /^\s*\|?\s*:?-{3,}\s*[:|\s-]/.test(lines[i + 1] || "")) {
      closeList();
      const heading = cells(line);
      const rows = [];
      i++;
      while (i + 1 < lines.length && lines[i + 1].includes("|")) rows.push(cells(lines[++i]));
      html += '<div class="table-wrap" tabindex="0" role="region" aria-label="Answer table"><table><thead><tr>' +
        heading.map(cell => '<th scope="col">' + cell + "</th>").join("") + "</tr></thead><tbody>" +
        rows.map(row => "<tr>" + row.map(cell => "<td>" + cell + "</td>").join("") + "</tr>").join("") +
        "</tbody></table></div>";
      continue;
    }

    const heading = line.match(/^#{1,6}\s+(.*)/);
    if (heading) { closeList(); html += "<h4>" + inlineMd(heading[1]) + "</h4>"; continue; }

    const item = line.match(/^([*+-]|\d+[.)])\s+(.*)/);
    if (item) {
      const marker = /^\d/.test(item[1]) ? "ol" : "ul";
      if (list !== marker) { closeList(); list = marker; html += "<" + list + ">"; }
      html += "<li>" + inlineMd(item[2]) + "</li>";
      continue;
    }

    closeList();
    html += "<p>" + inlineMd(line) + "</p>";
  }
  closeList();
  return html;
}

loadAnalysis("generate-insights-btn", "insights-status", "/api/insights", "Analyzing results…", data => {
  const commentaryEl = document.getElementById("insights-commentary");
  commentaryEl.innerHTML = data.commentary
    ? mdToHtml(data.commentary)
    : `<p class="insights-empty">No commentary available.</p>`;

  const el = document.getElementById("insights-stats");
  el.innerHTML = "";
  Object.entries(data.stats.columns).forEach(([col, s]) => {
    const div = document.createElement("div");
    div.className = "stat-card";
    let body = `
      <div class="stat-head">
        <span class="type-dot ${escapeHtml(s.type)}"></span>
        <span class="col-name"></span>
        <span class="type-label">${escapeHtml(s.type)}</span>
      </div>`;
    if (s.type === "numeric") {
      body += `<div class="metric-grid">
        <div class="metric"><div class="mv">${escapeHtml(s.min)}</div><div class="ml">Min</div></div>
        <div class="metric"><div class="mv">${escapeHtml(s.max)}</div><div class="ml">Max</div></div>
        <div class="metric"><div class="mv">${escapeHtml(s.avg)}</div><div class="ml">Avg</div></div>
        <div class="metric"><div class="mv">${escapeHtml(s.sum)}</div><div class="ml">Sum</div></div>
      </div>`;
      if (s.outliers) body += `<span class="warn-chip">⚠ ${s.outliers.length} possible outlier(s)</span>`;
    } else if (s.type === "categorical") {
      body += `<div class="metric-grid">
        <div class="metric"><div class="mv">${s.distinct_count}</div><div class="ml">Distinct values</div></div>
      </div>`;
      body += `<div class="top-values">Top: ${s.top_values.map(t => `<b>${escapeHtml(t[0])}</b> (${t[1]})`).join(", ")}</div>`;
    }
    if (s.missing_count) body += `<span class="warn-chip">⚠ ${s.missing_count} missing value(s)</span>`;
    div.innerHTML = body;
    div.querySelector(".col-name").textContent = col;
    el.appendChild(div);
  });
  if (data.stats.duplicate_rows) {
    const div = document.createElement("div");
    div.className = "stat-card";
    div.innerHTML = `
      <div class="stat-head"><span class="type-dot quality"></span><span class="col-name">Data Quality</span></div>
      <span class="warn-chip">⚠ ${data.stats.duplicate_rows} duplicate row(s) detected</span>`;
    el.appendChild(div);
  }
});

document.getElementById("schema-toggle").addEventListener("click", () => {
  const collapsed = document.getElementById("schema-tree").classList.toggle("collapsed");
  const button = document.getElementById("schema-toggle");
  button.classList.toggle("collapsed", collapsed);
  button.setAttribute("aria-expanded", String(!collapsed));
});

// ---------- Initial load ----------
document.getElementById("new-connection-fields").hidden = access.canConnect !== "true";
document.getElementById("reindex-btn").hidden = access.canReindex !== "true";
showPage(location.hash.slice(1));
loadHistoryList();
if (advanced || chatConnection) loadSavedConnections();

// A page reload keeps the database opened in this session (the server still holds it; access is re-checked on every request).
async function restoreSessionConnection() {
  if (access.waiting === "true") return;
  let data;
  try { data = await (await apiFetch("/api/session/connection")).json(); } catch (_e) { return; }
  if (!data.ok || !data.connected) return;
  state.connected = true;
  state.activeConversationId = data.conversation_id || null;
  window.DataPilotActiveConnection = data.connection_id || "current";
  clearSchemaDetails();
  renderSchema(data.tables || []);
  startIndexPolling(data.index);
  showConnection(true, data);
  resetChat();
  if (data.messages && data.messages.length) renderHistory(data.messages);
  if (advanced) loadSavedConnections();
  window.dispatchEvent(new CustomEvent("datapilot:connection-changed"));
}
restoreSessionConnection();

// ---------- Profile picture ----------
function setAvatar(version) {
  const initial = (document.querySelector(".acct-name")?.textContent || "?").trim().charAt(0).toUpperCase();
  document.querySelectorAll("[data-avatar]").forEach(a => {
    a.classList.toggle("has-image", !!version);
    a.replaceChildren(version ? el("img", { src: `/api/me/avatar?v=${version}`, alt: "" }) : document.createTextNode(initial));
  });
  document.getElementById("avatar-remove")?.classList.toggle("hidden", !version);
}
document.querySelectorAll("[data-avatar]").forEach(a => a.classList.toggle("has-image", !!a.querySelector("img")));

const avatarInput = document.getElementById("avatar-input");
if (avatarInput) {
  const avatarStatus = document.getElementById("avatar-status");
  avatarInput.addEventListener("change", async () => {
    const file = avatarInput.files[0];
    avatarInput.value = "";
    if (!file) return;
    avatarStatus.className = "status";
    if (!/^image\/(png|jpeg|webp|gif)$/.test(file.type)) { avatarStatus.className = "status err"; avatarStatus.textContent = "Use a PNG, JPEG, WebP or GIF image."; return; }
    if (file.size > 2 * 1024 * 1024) { avatarStatus.className = "status err"; avatarStatus.textContent = "The image is larger than 2 MB."; return; }
    avatarStatus.textContent = "Uploading…";
    const fd = new FormData();
    fd.append("avatar", file);
    const resp = await apiFetch("/api/me/avatar", { method: "POST", body: fd });
    const data = await resp.json().catch(() => ({ ok: false, error: `Upload failed (HTTP ${resp.status})` }));
    if (!data.ok) { avatarStatus.className = "status err"; avatarStatus.textContent = data.error || "The picture could not be saved."; return; }
    avatarStatus.textContent = "";
    setAvatar(data.avatar_version);
    toast("Profile picture updated.");
  });
  document.getElementById("avatar-remove")?.addEventListener("click", async () => {
    const ok = await confirmDialog({ title: "Remove your profile picture?", body: "Your initial is shown instead.", confirmText: "Remove", danger: true });
    if (!ok) return;
    const resp = await apiFetch("/api/me/avatar", { method: "DELETE" });
    const data = await resp.json().catch(() => ({}));
    if (!data.ok) { toast(data.error || "The picture could not be removed.", { kind: "error" }); return; }
    setAvatar(null);
    toast("Profile picture removed.");
  });
}
