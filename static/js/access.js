/* Waiting screen + "Open a Ticket", the Database overview page, and the Database access page (who can view / query / manage each
   connected database). All values from the server are inserted with textContent (el()). The UI only shows what the server already
   allowed: every one of these endpoints checks the caller's permissions and organisation itself. */
(function () {
  const $ = (id) => document.getElementById(id);
  const ds = document.body.dataset;
  const fmtDate = (iso) => { try { return new Date(iso + (iso && !/[zZ+]/.test(iso.slice(-6)) ? "Z" : "")).toLocaleString(); } catch (_e) { return iso || ""; } };
  const setStatus = (node, text, kind) => { if (!node) return; node.textContent = text || ""; node.className = "status" + (kind ? " " + kind : ""); };
  async function getJson(url) {
    const r = await apiFetch(url);
    let data = {};
    try { data = await r.json(); } catch (_e) { data = { ok: false, error: `Request failed (HTTP ${r.status})` }; }
    return { status: r.status, data };
  }
  async function send(method, url, body) {
    const r = await apiFetch(url, { method, headers: { "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
    let data = {};
    try { data = await r.json(); } catch (_e) { data = { ok: false, error: `Request failed (HTTP ${r.status})` }; }
    return { status: r.status, data };
  }

  // ------------------------------------------------------------------ waiting screen + tickets
  function renderTickets(tickets) {
    const box = $("waiting-tickets");
    if (!box) return;
    const list = $("waiting-ticket-list");
    list.replaceChildren(...(tickets || []).map(t => el("li", { class: "ticket-item" },
      el("span", { class: "ticket-no", text: t.number }),
      el("span", { class: "meta", text: `opened ${fmtDate(t.created_at)}` }),
      el("span", { class: `badge ${t.sent_at ? "st-confirmed" : "st-possible"}`, text: t.sent_at ? "Sent" : "Not sent yet" }),
      t.status === "resolved" ? el("span", { class: "badge st-confirmed", text: "Resolved" }) : null,
      !t.sent_at ? el("button", { type: "button", class: "btn-link", text: "Review and send", onclick: () => openTicketDialog(t.id) }) : null)));
    box.classList.toggle("hidden", !(tickets || []).length);
  }

  async function checkAccess(manual) {
    const { data } = await getJson("/api/access/status");
    if (!data.ok) return;
    if (!data.waiting) {          // a database was shared (or the account can now connect one): open the workspace
      setStatus($("waiting-status"), "Access granted - opening your workspace…", "ok");
      window.location.replace("/");
      return;
    }
    renderTickets(data.tickets);
    if (manual) setStatus($("waiting-status"), "No database has been shared with you yet.", "");
  }

  const dlg = $("ticket-dialog");
  let currentTicket = null;
  function showStep(n) {
    $("ticket-step-1").classList.toggle("hidden", n !== 1);
    $("ticket-step-2").classList.toggle("hidden", n !== 2);
  }
  function fillDraft(ticket) {
    currentTicket = ticket;
    const d = ticket.draft || {};
    $("ticket-number").textContent = ticket.number;
    $("ticket-to").textContent = (d.to || []).length ? d.to.join(", ") : "No recipient configured";
    $("ticket-subject").textContent = d.subject || "";
    $("ticket-body").textContent = d.body || "";
    const noTo = !(d.to || []).length;
    $("ticket-no-recipient").classList.toggle("hidden", !noTo);
    $("ticket-send").disabled = noTo || !!ticket.sent_at;
    const mail = $("ticket-mailto");
    mail.classList.toggle("hidden", !d.mailto);
    mail.href = d.mailto || "#";
    setStatus($("ticket-status-2"), ticket.sent_at ? `Already sent on ${fmtDate(ticket.sent_at)}.` : "", ticket.sent_at ? "ok" : "");
    showStep(2);
  }
  async function openTicketDialog(ticketId) {
    setStatus($("ticket-status-1"), "");
    if (ticketId) {
      const { data } = await getJson(`/api/tickets/${ticketId}`);
      if (!data.ok) { toast(data.error || "The ticket could not be opened.", { kind: "error" }); return; }
      fillDraft(data.ticket);
    } else {
      $("ticket-note").value = "";
      showStep(1);
    }
    dlg.showModal();
  }
  if (dlg) {
    $("open-ticket-btn")?.addEventListener("click", () => openTicketDialog(null));
    $("waiting-refresh")?.addEventListener("click", () => checkAccess(true));
    dlg.querySelectorAll("[data-ticket-cancel]").forEach(b => b.addEventListener("click", () => { dlg.close(); checkAccess(false); }));
    $("ticket-prepare").addEventListener("click", async (e) => {
      e.target.disabled = true;
      setStatus($("ticket-status-1"), "Creating your ticket…");
      try {
        const { data } = await send("POST", "/api/tickets", { message: $("ticket-note").value });
        if (!data.ok) { setStatus($("ticket-status-1"), data.error || "The ticket could not be created.", "err"); return; }
        fillDraft(data.ticket);
      } finally { e.target.disabled = false; }
    });
    $("ticket-send").addEventListener("click", async (e) => {
      if (!currentTicket) return;
      e.currentTarget.disabled = true;
      setStatus($("ticket-status-2"), "Sending…");
      const { data } = await send("POST", `/api/tickets/${currentTicket.id}/send`, { via: "app" });
      if (!data.ok) { setStatus($("ticket-status-2"), data.error || "The email could not be sent.", "err"); e.currentTarget.disabled = false; return; }
      currentTicket.sent_at = data.ticket.sent_at;
      setStatus($("ticket-status-2"), `Sent. Your ticket number is ${data.ticket.number}; you will see the database here once access is granted.`, "ok");
      toast(`Request ${data.ticket.number} sent.`);
      checkAccess(false);
    });
    $("ticket-mailto").addEventListener("click", async () => {
      if (!currentTicket || currentTicket.sent_at) return;    // the mail app opens; the user sends from there
      const { data } = await send("POST", `/api/tickets/${currentTicket.id}/send`, { via: "mail_app" });
      if (data.ok) { currentTicket.sent_at = data.ticket.sent_at; $("ticket-send").disabled = true; checkAccess(false); }
    });
  }
  if (ds.waiting === "true") {
    checkAccess(false);
    setInterval(() => { if (!document.hidden && !(dlg && dlg.open)) checkAccess(false); }, 30000);
  }

  // ------------------------------------------------------------------ database overview
  const CERT = { confirmed: ["Confirmed", "cert-confirmed"], likely: ["Fairly sure", "cert-likely"], uncertain: ["Best guess", "cert-uncertain"],
                 unknown: ["Not understood yet", "cert-unknown"] };
  const cert = (status, title) => el("span", { class: `cert ${CERT[status]?.[1] || "cert-unknown"}`, title: title || "", text: CERT[status]?.[0] || status });
  let overview = null;
  let overviewDbs = [];

  function overviewEmpty(text, action) {
    const box = $("overview-empty");
    box.replaceChildren(el("p", { text }), action || "");
    box.classList.remove("hidden");
    $("overview-body").classList.add("hidden");
    $("ov-intro").classList.add("hidden");
  }

  // The overview always describes the database open in THIS session, as the server reports it ("active"): before a database is
  // connected nothing database-specific is shown, and no other database (the first saved one, an earlier test database) stands in
  // for it. Every switch clears what was shown before, and a late answer for an earlier database is ignored (overviewSeq).
  let overviewActive = null;
  let overviewSeq = 0;
  let overviewShownId = null;

  function clearOverviewView() {
    clearTimeout(overviewPoll);
    overview = null;
    overviewShownId = null;
    $("overview-body").classList.add("hidden");
    $("ov-intro").classList.add("hidden");
    $("overview-error").classList.add("hidden");
  }

  async function loadOverviewList() {
    const sel = $("overview-db");
    if (!sel) return;
    const seq = ++overviewSeq;
    const { data } = await getJson("/api/overview/databases");
    if (seq !== overviewSeq) return;
    overviewDbs = data.ok ? data.databases : [];
    overviewActive = data.ok && data.active != null ? String(data.active) : null;
    const canSwitch = !!(data.ok && data.can_switch);
    sel.replaceChildren(
      ...(overviewActive ? [] : [el("option", { value: "", text: overviewDbs.length ? "Choose a database…" : "No database available" })]),
      ...overviewDbs.map(d => el("option", { value: d.id, text: String(d.id) === overviewActive ? `${d.name} (connected)` : d.name })));
    sel.value = overviewActive || "";
    saveCurrentCard($("overview-unsaved"), overviewActive === "current" ? overviewDbs.find(d => d.id === "current") : null,
      (id) => { loadOverviewList().then(() => { if (String(overviewActive) !== String(id)) loadOverview(id); }); });
    sel.closest(".overview-picker").classList.toggle("hidden", !overviewDbs.length && !canSwitch);
    sel.classList.toggle("hidden", !overviewDbs.length);
    $("overview-connect-new").classList.toggle("hidden", !(canSwitch && data.can_connect));
    $("overview-switch-status").textContent = "";
    if (overviewActive) { loadOverview(overviewActive); return; }
    clearOverviewView();
    const actions = el("div", { class: "ov-empty-actions" },
      data.can_connect ? el("button", { type: "button", class: "btn-primary small", "data-go-to": "connections", text: "Connect a database" }) : null);
    let text;
    if (data.can_connect) {
      text = "No database is connected yet. Connect a database so DataPilot can analyse it and explain, in plain words, what its data "
        + "contains and what it means for your business." + (overviewDbs.length ? " You can also choose one of your saved databases above." : "");
    } else if (overviewDbs.length) {
      text = "No database is open yet. Choose one of the databases shared with you above; DataPilot then explains, in plain words, "
        + "what its data contains and what it means for your business.";
    } else {
      text = "No database has been shared with you yet.";
    }
    overviewEmpty(text, actions);
  }

  // Choosing a database in the picker makes it the session's active database (the same /api/connect the rest of the app uses:
  // RBAC and tenant checks on the server). A database shared for viewing only is shown without opening it.
  async function switchOverviewDatabase(id) {
    const status = $("overview-switch-status");
    if (!id || String(id) === overviewActive) return;
    const db = overviewDbs.find(d => String(d.id) === String(id));
    clearOverviewView();
    if (db && db.can_ask && id !== "current") {
      $("overview-loading").classList.remove("hidden");
      await connectWithSavedId(id, status);
      $("overview-loading").classList.add("hidden");
      if (status.classList.contains("err")) { loadOverviewList(); return; }    // the switch was refused: keep the active one
      status.textContent = "";
      loadOverviewList();
      return;
    }
    loadOverview(id);
  }

  let overviewPoll = null;
  async function loadOverview(id, quiet) {
    const seq = ++overviewSeq;
    if (String(id) !== String(overviewShownId)) clearOverviewView();     // never show another database's content meanwhile
    clearTimeout(overviewPoll);
    $("overview-empty").classList.add("hidden");
    $("overview-error").classList.add("hidden");
    if (!quiet) $("overview-loading").classList.remove("hidden");
    try {
      const { data } = await getJson(`/api/overview/${id}`);
      if (seq !== overviewSeq) return;                                   // a newer choice was made meanwhile
      if (!data.ok) { const e = $("overview-error"); e.textContent = data.error || "The overview could not be loaded."; e.classList.remove("hidden"); return; }
      overview = data.overview;
      overviewShownId = String(id);
      renderOverview();
      if (overview.analysing) overviewPoll = setTimeout(() => {      // refresh while the analysis runs, only on this page
        if ($("tab-overview").classList.contains("active") && overviewShownId === String(id)) loadOverview(id, true);
      }, 5000);
    } finally { if (seq === overviewSeq) $("overview-loading").classList.add("hidden"); }
  }

  function stat(label, value) { return el("div", {}, el("dt", { text: label }), el("dd", { text: String(value) })); }

  function renderOverview() {
    const o = overview;
    $("overview-body").classList.remove("hidden");
    $("ov-name").textContent = o.database;
    $("ov-dbtype").textContent = ({ sqlite: "SQLite database", postgresql: "PostgreSQL database", mssql: "SQL Server database", mongodb: "MongoDB database" })[o.db_type] || "Database";
    $("ov-about").textContent = o.about;
    const acc = $("ov-access");
    acc.textContent = ({ view: "View access: you can use this database", query: "Query access: you use and manage this database" })[o.your_access] || "";
    acc.className = "badge st-confirmed";
    const ask = $("ov-ask");
    ask.classList.toggle("hidden", !o.can_ask);
    ask.onclick = async () => {
      const id = $("overview-db").value;
      if (String(window.DataPilotActiveConnection || "") !== String(id)) await connectWithSavedId(id, $("chat-connect-status") || $("connect-status"));
      showPage("chat", true);
    };
    const c = o.counts;
    $("ov-stats").replaceChildren(stat("Tables", c.tables), stat("Columns", c.columns), stat("Connections between tables", c.relationships),
      stat("Tables understood", `${c.tables - c.unknown} of ${c.tables}`));
    renderIntro();
    renderMap();
    renderTables();
    renderRelationships();
  }

  // "Understanding your data": the database explained in plain words for a business reader, built only from what the overview
  // already contains (what DataPilot discovered and people confirmed); nothing is invented and no row contents are shown.
  const humanName = n => String(n).replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/[_\-.]+/g, " ").trim().toLowerCase();
  // 'Master records of customers' -> 'customers': filler words of a technical reading are left out for a business reader
  const plainWords = s => String(s).replace(/^\s*(?:the\s+)?(?:master\s+|main\s+|reference\s+)?(?:records?|details|data|information|entries|list|table)\s+(?:of|about|for|on)\s+/i, "").trim();
  const plainName = t => (t && (t.status === "confirmed" || t.status === "likely") && t.description ? plainWords(t.description) : humanName(t?.name || ""));
  function listWords(names, max = 4) {
    const words = [...new Set(names.map(n => plainName(tableByName()[n]) || humanName(n)).filter(Boolean).map(w => w.charAt(0).toLowerCase() + w.slice(1)))];
    const shown = words.slice(0, max);
    const rest = words.length - shown.length;
    const joined = shown.length > 1 ? `${shown.slice(0, -1).join(", ")} and ${shown[shown.length - 1]}` : (shown[0] || "");
    return rest > 0 ? `${joined}, and ${rest} more` : joined;
  }

  function renderIntro() {
    const o = overview;
    const box = $("ov-intro");
    if (!o || !o.tables.length) { box.classList.add("hidden"); return; }
    box.classList.remove("hidden");
    const understood = o.tables.filter(t => t.status !== "unknown");
    const points = [];
    const note = $("ov-intro-note");
    note.textContent = "";
    if (!understood.length) {
      $("ov-intro-lead").textContent = o.analysing
        ? `DataPilot is reading ${o.database} (${o.counts.tables} tables) right now. When it has finished, this section explains in plain words what the data is about: what your business keeps track of in it, what activity it records, and how the parts relate to each other.`
        : `${o.database} has ${o.counts.tables} tables. DataPilot has not worked out yet what they mean, so this section can only explain the data after the analysis has run.`;
      $("ov-intro-points").replaceChildren();
      return;
    }
    const group = key => (o.groups.find(g => g.key === key) || { tables: [] }).tables;
    const records = group("records"), activity = group("activity"), reference = group("reference"), links = group("links");
    if (records.length) points.push(["What it keeps track of", `The main things your business records here: ${listWords(records)}.`]);
    if (activity.length) points.push(["What happens in it", `Activity and events recorded over time: ${listWords(activity)}.`]);
    if (reference.length) points.push(["Lists and codes", `Reference lists that explain the codes used elsewhere: ${listWords(reference)}.`]);
    if (links.length) points.push(["Links", `Tables that connect records to each other: ${listWords(links)}.`]);
    if (!records.length && !activity.length) {
      const central = [...understood].sort((a, b) => b.connections - a.connections).slice(0, 4).map(t => t.name);
      points.push(["What it is about", `Its central subjects are ${listWords(central)}.`]);
    }
    const hub = [...o.tables].sort((a, b) => b.connections - a.connections)[0];
    if (hub && hub.connections > 0 && hub.related_tables.length) {
      points.push(["How it fits together", `Most of the data revolves around ${plainName(hub).charAt(0).toLowerCase() + plainName(hub).slice(1)}, which is connected to ${listWords(hub.related_tables, 5)}.`]);
    }
    const rows = o.tables.reduce((s, t) => s + (Number(t.row_count) || 0), 0);
    if (rows > 0) points.push(["How much data", `About ${rows.toLocaleString()} records across ${o.counts.tables} tables.`]);
    $("ov-intro-lead").textContent = `In plain words, this is what ${o.database} holds and how its parts relate, as DataPilot understood it.`;
    $("ov-intro-points").replaceChildren(...points.map(([k, v]) => el("li", {}, el("b", { text: k }), el("span", { text: v }))));
    const unknown = o.counts.tables - understood.length;
    if (unknown > 0) note.textContent = `${unknown} of ${o.counts.tables} tables are not understood yet, so they are left out of this summary.`;
    else if (o.counts.uncertain) note.textContent = "Some descriptions are DataPilot's best guess; the table list below shows how sure it is about each one.";
  }

  const tableByName = () => Object.fromEntries((overview?.tables || []).map(t => [t.name, t]));

  function tableChip(name) {
    const t = tableByName()[name];
    return el("button", { type: "button", class: `table-chip st-${t?.status || "unknown"}`, title: t?.description || "Not understood yet",
      onclick: () => openTable(name) }, name);
  }

  // The analysis banner says which step is running, how far it is and when it last moved, so a slow analysis (the local AI model
  // shared with other work) is visibly progressing rather than an endless spinner.
  const PHASE_WORDS = { queued: "Waiting for its turn", extracting: "Reading the structure", profiling: "Looking at the data",
    relationships: "Finding how the tables connect", semantics: "Working out what each table means",
    documents: "Writing what it learned", embedding: "Preparing search", storing: "Saving the results" };
  const PHASE_ORDER = ["queued", "extracting", "profiling", "relationships", "semantics", "documents", "embedding", "storing"];
  function analysisNote(a) {
    const text = el("span", {}, " DataPilot is analysing this database. This page updates by itself when the analysis is finished.");
    const note = el("div", { class: "ov-note", role: "status" }, el("span", { class: "spinner", "aria-hidden": "true" }), text);
    if (!a || !a.phase) return note;
    const step = PHASE_ORDER.indexOf(a.phase);
    const pct = Math.max(0, Math.min(100, Math.round((Number(a.progress) || 0) * 100)));
    let moved = "";
    if (a.updated_at) {
      const mins = Math.round((Date.now() - new Date(a.updated_at).getTime()) / 60000);
      if (Number.isFinite(mins)) moved = mins < 1 ? " Last progress: just now." : ` Last progress: ${mins} minute${mins === 1 ? "" : "s"} ago.`;
    }
    text.textContent = ` Analysing: ${PHASE_WORDS[a.phase] || a.message || "working"}${step > 0 ? ` (step ${step} of ${PHASE_ORDER.length - 1})` : ""}, ${pct}% done.${moved}`
      + (a.phase === "semantics" ? " This step uses the local AI model and can take several minutes when the model is busy with other work." : "")
      + " The page updates by itself.";
    note.appendChild(el("span", { class: "ov-progress", "aria-hidden": "true" }, el("i", { style: `width:${pct}%` })));
    return note;
  }

  function renderMap() {
    const o = overview;
    const box = $("ov-map");
    box.innerHTML = "";
    if (o.analysing) box.appendChild(analysisNote(o.analysis));
    else if (!o.analysed) box.appendChild(el("p", { class: "ov-note", text: "DataPilot has not analysed this database yet. Only table and column names and types are shown below. A SQL Expert can start the analysis by opening the database." }));
    box.appendChild(el("h3", { class: "ov-h", text: "What kind of information it holds" }));
    box.appendChild(el("div", { class: "ov-groups" }, o.groups.map(g => el("article", { class: `ov-group grp-${g.key}` },
      el("h4", {}, g.title, el("span", { class: "count-chip", text: String(g.tables.length) })),
      el("p", { class: "meta", text: g.description }),
      el("div", { class: "chip-wrap" }, g.tables.map(tableChip))))));
    if (o.areas.length) {
      box.appendChild(el("h3", { class: "ov-h", text: "How the parts fit together" }));
      box.appendChild(el("p", { class: "meta", text: "Tables that refer to each other form one area of the database. The table most others connect to is named first." }));
      box.appendChild(el("div", { class: "ov-areas" }, o.areas.map(a => el("article", { class: "ov-area" },
        el("h4", {}, `Around ${a.hub}`), el("p", { class: "meta", text: `${a.tables.length} tables · ${a.relationship_count} connections` }),
        el("div", { class: "chip-wrap" }, tableChip(a.hub), a.tables.filter(n => n !== a.hub).map(tableChip))))));
    }
    if (o.standalone_tables.length) {
      box.appendChild(el("details", { class: "ov-standalone" }, el("summary", { text: `${o.standalone_tables.length} tables with no known connection to others` }),
        el("div", { class: "chip-wrap" }, o.standalone_tables.map(tableChip))));
    }
  }

  function columnRow(c) {
    return el("li", { class: "ov-col" + (c.important ? " important" : "") },
      el("div", { class: "ov-col-head" }, el("code", { text: c.name }), el("span", { class: "meta", text: [c.kind, c.type].filter(Boolean).join(" · ") }), cert(c.status, c.source || "")),
      el("p", { class: c.description ? "" : "meta", text: c.description || "DataPilot could not tell what this column holds yet." }),
      c.links_to.length ? el("p", { class: "ov-link", text: "Links to " + c.links_to.join(", ") }) : null);
  }

  function tableCard(t, open) {
    const important = t.columns.filter(c => c.important);
    const others = t.columns.filter(c => !c.important);
    return el("details", { class: "ov-table", id: `ov-t-${t.name}`, open: open || false },
      el("summary", {}, el("span", { class: "ov-tname", text: t.name }), cert(t.status, t.source || ""),
        el("span", { class: "meta", text: `${t.column_count} columns${t.row_count != null ? ` · ${Number(t.row_count).toLocaleString()} rows` : ""}` })),
      el("p", { class: "ov-tdesc" + (t.description ? "" : " meta"), text: t.description || "DataPilot could not tell what this table holds yet." }),
      t.related_tables.length ? el("p", { class: "ov-related" }, "Connected to: ", ...t.related_tables.map(tableChip)) : null,
      important.length ? el("h5", { text: "Important columns" }) : null,
      important.length ? el("ul", { class: "ov-cols" }, important.map(columnRow)) : null,
      others.length ? el("details", { class: "ov-more" }, el("summary", { text: `${important.length ? "Other" : "All"} columns (${others.length})` }),
        el("ul", { class: "ov-cols" }, others.map(columnRow))) : null);
  }

  function renderTables() {
    const q = ($("ov-search").value || "").toLowerCase().trim();
    const f = $("ov-filter").value;
    const list = $("ov-table-list");
    const rows = overview.tables.filter(t => (!f || (f === "unknown" ? t.status === "unknown" : t.status !== "unknown"))
      && (!q || t.name.toLowerCase().includes(q) || (t.description || "").toLowerCase().includes(q)
          || t.columns.some(c => c.name.toLowerCase().includes(q) || (c.description || "").toLowerCase().includes(q))));
    list.replaceChildren(...(rows.length ? rows.map(t => tableCard(t, !!q && rows.length <= 3)) : [el("p", { class: "manage-empty", text: "No table matches." })]));
  }

  function renderRelationships() {
    const box = $("ov-relationships");
    const rels = overview.relationships;
    if (!rels.length) {
      box.replaceChildren(el("p", { class: "manage-empty", text: "DataPilot found no connections between tables in this database." }));
      return;
    }
    const sorted = rels.slice().sort((a, b) => ["confirmed", "likely", "uncertain"].indexOf(a.status) - ["confirmed", "likely", "uncertain"].indexOf(b.status));
    box.replaceChildren(el("p", { class: "meta", text: "A connection means rows of one table refer to rows of another, for example a payment that belongs to an account." }),
      el("ul", { class: "ov-rels" }, sorted.map(r => el("li", { class: "ov-rel" },
        el("div", { class: "ov-rel-line" }, tableChip(r.from_table), el("span", { class: "ov-arrow", "aria-hidden": "true", text: "→" }), tableChip(r.to_table), cert(r.status, r.status_label)),
        el("p", { text: r.sentence }), el("p", { class: "meta", text: r.status_label })))));
  }

  function setOvTab(key) {
    document.querySelectorAll(".ov-tab").forEach(b => { const on = b.dataset.ov === key; b.classList.toggle("active", on); b.setAttribute("aria-pressed", String(on)); });
    ["map", "tables", "relationships"].forEach(k => $(`ov-${k}`).classList.toggle("hidden", k !== key));
  }
  function openTable(name) {
    setOvTab("tables");
    $("ov-search").value = "";
    $("ov-filter").value = "";
    renderTables();
    const card = $(`ov-t-${name}`);
    if (card) { card.open = true; card.scrollIntoView({ behavior: "smooth", block: "start" }); }
  }
  if ($("tab-overview")) {
    $("overview-db").addEventListener("change", e => switchOverviewDatabase(e.target.value));
    // the database changed elsewhere (Connections page, chat, disconnect, page reload): follow it
    window.addEventListener("datapilot:connection-changed", () => { if ($("tab-overview")?.classList.contains("active")) loadOverviewList(); });
    document.querySelectorAll(".ov-tab").forEach(b => b.addEventListener("click", () => setOvTab(b.dataset.ov)));
    $("ov-search").addEventListener("input", () => overview && renderTables());
    $("ov-filter").addEventListener("change", () => overview && renderTables());
  }

  // An uploaded database connected without saving exists only in this browser session: nobody else can see it and it cannot be
  // shared. This card explains that and saves it (POST /api/connections/current/save).
  function saveCurrentCard(box, db, onSaved) {
    if (!box) return;
    if (!db) { box.classList.add("hidden"); box.replaceChildren(); return; }
    const suggested = db.name.replace(/ \(not saved\)$/, "").replace(/\.(db|sqlite3?|db3)$/i, "").replace(/[_-]+/g, " ").trim();
    const name = el("input", { type: "text", value: suggested, "aria-label": "Connection name", maxlength: "120" });
    const status = el("p", { class: "status", role: "status" });
    const btn = el("button", { type: "submit", class: "btn-primary small", text: "Save this database" });
    box.replaceChildren(
      el("div", { class: "unsaved-text" }, el("h2", { text: "This database is not saved yet" }),
        el("p", { class: "manage-sub", text: db.can_save
          ? `"${suggested}" is open only in your current session. Nobody else can see it, and it cannot be shared. Save it to reopen it later and give people access.`
          : `"${suggested}" is open only in your current session. To share a server database, connect it again with "Save this connection" ticked.` })),
      db.can_save ? el("form", { class: "grant-form", onsubmit: async (e) => {
        e.preventDefault();
        btn.disabled = true;
        setStatus(status, "Saving…");
        const r = await send("POST", "/api/connections/current/save", { name: name.value });
        btn.disabled = false;
        if (!r.data.ok) { setStatus(status, r.data.error || "The database could not be saved.", "err"); return; }
        window.DataPilotActiveConnection = r.data.id;
        toast(`Saved "${r.data.name}". DataPilot is analysing it; you can now give people access.`);
        if (typeof loadSavedConnections === "function") loadSavedConnections();
        onSaved(r.data.id);
      } }, name, btn) : null, status);
    box.classList.remove("hidden");
  }

  // ------------------------------------------------------------------ database access management
  const LEVELS = [["view", "View"], ["query", "Query"]];
  const ROLE_NAME = { user: "Normal User", expert: "SQL Expert", admin: "Admin" };
  const lvlBadge = (lvl) => lvl ? el("span", { class: `lvl lvl-${lvl}`, text: LEVELS.find(x => x[0] === lvl)?.[1] || lvl }) : el("span", { class: "lvl lvl-none", text: "No access" });

  async function loadRequests() {
    const box = $("access-requests");
    const { data } = await getJson("/api/admin/access-requests?status=open");
    const chip = $("requests-count");
    if (!data.ok) { box.replaceChildren(el("p", { class: "status err", text: data.error || "Not allowed." })); return []; }
    chip.textContent = String(data.tickets.length);
    chip.classList.toggle("hidden", !data.tickets.length);
    box.replaceChildren(...(data.tickets.length ? data.tickets.map(t => el("div", { class: "request-row" },
      el("span", { class: "ticket-no", text: t.number }),
      el("span", {}, el("strong", { text: t.requester || "?" }), el("span", { class: "meta", text: ` · ${fmtDate(t.created_at)}${t.sent_at ? "" : " · email not sent yet"}` })),
      el("span", { class: "request-note meta", text: t.message || "No details given." }),
      el("button", { type: "button", class: "btn-secondary small", text: "Mark resolved", onclick: async () => {
        const r = await send("POST", `/api/admin/access-requests/${t.id}/resolve`);
        setStatus($("access-status"), r.data.ok ? `Request ${t.number} resolved.` : (r.data.error || "Not allowed."), r.data.ok ? "ok" : "err");
        loadRequests();
      } }))) : [el("p", { class: "manage-empty", text: "No open requests." })]));
    return data.tickets;
  }

  function grantForm(c) {
    const who = el("select", { "aria-label": `Person to give access to ${c.name}` }, el("option", { value: "", text: "Choose a person…" }),
      c.people.filter(p => p.active && p.reason !== "connected this database").map(p =>
        el("option", { value: p.user_id, text: `${p.username} (${ROLE_NAME[p.workspace_role] || "?"})${p.access ? " · now " + p.access : ""}` })));
    const level = el("select", { "aria-label": "Access level" }, LEVELS.map(([v, t]) => el("option", { value: v, text: t, selected: v === "view" })));
    const hint = el("span", { class: "meta grant-hint" });
    const sync = () => {
      // Query includes managing connections: only accounts that may connect databases (SQL Experts, Admins) can receive it.
      // The server enforces the same rule.
      const person = c.people.find(p => String(p.user_id) === who.value);
      const mayQuery = !!(person && person.may_receive_query);
      level.querySelector('option[value="query"]').disabled = !mayQuery;
      if (!mayQuery && level.value === "query") level.value = "view";
      hint.textContent = person && !mayQuery ? "Normal Users can receive View only (they can still ask questions and use dashboards)." : "";
    };
    who.addEventListener("change", sync);
    sync();
    const btn = el("button", { type: "submit", class: "btn-primary small", text: "Give access" });
    return el("form", { class: "grant-form", onsubmit: async (e) => {
      e.preventDefault();
      if (!who.value) { setStatus($("access-status"), "Choose a person first.", "err"); return; }
      btn.disabled = true;
      const r = await send("POST", `/api/admin/connections/${c.id}/grants`, { user_id: Number(who.value), access: level.value });
      btn.disabled = false;
      const person = c.people.find(p => String(p.user_id) === who.value);
      setStatus($("access-status"), r.data.ok ? `${person?.username} now has ${level.value} access to ${c.name}.` : (r.data.error || "Not allowed."), r.data.ok ? "ok" : "err");
      if (r.data.ok) loadAccess();
    } }, who, level, btn, hint);
  }

  function peopleTable(c) {
    const grantsByUser = Object.fromEntries(c.grants.filter(g => g.user_id).map(g => [g.user_id, g]));
    const tbl = el("table", { class: "access-table" }, el("thead", {}, el("tr", {}, ["Person", "Account type", "Access", "Uses it", "Asks questions", "Manages & shares", "Why", "Granted by", ""].map(h => el("th", { text: h })))));
    const tb = el("tbody");
    c.people.forEach(p => {
      const g = grantsByUser[p.user_id];
      const yes = (v) => el("span", { class: v ? "yes" : "no", text: v ? "Yes" : "No" });
      const changer = g ? el("select", { "aria-label": `Change access of ${p.username}`, class: "level-select" },
        LEVELS.map(([v, t]) => el("option", { value: v, text: t, selected: v === g.access, disabled: v === "query" && !p.may_receive_query }))) : null;
      changer?.addEventListener("change", async () => {
        const r = await send("POST", `/api/admin/connections/${c.id}/grants`, { user_id: p.user_id, access: changer.value });
        setStatus($("access-status"), r.data.ok ? `${p.username} now has ${changer.value} access.` : (r.data.error || "Not allowed."), r.data.ok ? "ok" : "err");
        loadAccess();
      });
      const revoke = g ? el("button", { type: "button", class: "btn-danger-link", text: "Revoke", onclick: async () => {
        const ok = await confirmDialog({ title: `Revoke ${p.username}'s access to ${c.name}?`, body: "It stops immediately, including in sessions that are open now.", confirmText: "Revoke", danger: true });
        if (!ok) return;
        const r = await send("DELETE", `/api/admin/connections/${c.id}/grants/${g.id}`);
        setStatus($("access-status"), r.data.ok ? `${p.username} no longer has access to ${c.name}.` : (r.data.error || "Not allowed."), r.data.ok ? "ok" : "err");
        loadAccess();
      } }) : null;
      tb.appendChild(el("tr", { class: p.access ? "" : "row-none" },
        el("td", {}, el("strong", { text: p.username }), p.active ? null : el("span", { class: "meta", text: " (deactivated)" })),
        el("td", { class: "meta", text: ROLE_NAME[p.workspace_role] || "-" }),
        el("td", {}, changer || lvlBadge(p.access)),
        el("td", {}, yes(p.can_use)), el("td", {}, yes(p.can_ask)), el("td", {}, yes(p.can_manage)),
        el("td", { class: "meta", text: p.reason }),
        el("td", { class: "meta", text: g ? `${g.granted_by || "-"}${g.granted_at ? " · " + fmtDate(g.granted_at) : ""}` : "" }),
        el("td", {}, revoke)));
    });
    tbl.appendChild(tb);
    return el("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": `Access to ${c.name}` }, tbl);
  }

  function roleGrants(c) {
    const rg = c.grants.filter(g => g.role);
    if (!rg.length) return null;
    return el("p", { class: "meta role-grants" }, "Also shared with roles: ", ...rg.map(g => el("span", { class: "chip" }, `${g.role} · ${g.access}`,
      el("button", { type: "button", class: "chip-x", "aria-label": `Revoke role ${g.role}`, title: "Revoke", text: "×", onclick: async () => {
        const r = await send("DELETE", `/api/admin/connections/${c.id}/grants/${g.id}`);
        setStatus($("access-status"), r.data.ok ? "Role access revoked." : (r.data.error || "Not allowed."), r.data.ok ? "ok" : "err");
        loadAccess();
      } }))));
  }

  async function loadAccess() {
    const list = $("access-list");
    const [{ data }, , cur] = await Promise.all([getJson("/api/admin/connections"), loadRequests(), getJson("/api/overview/databases")]);
    saveCurrentCard($("access-current"), (cur.data.databases || []).find(d => d.id === "current"), () => loadAccess());
    if (!data.ok) { list.replaceChildren(el("p", { class: "status err", text: data.error || "Not allowed." })); return; }
    if (!data.connections.length) {
      list.replaceChildren(el("div", { class: "manage-empty empty-action" }, el("p", { text: "You do not manage any saved database yet. Connect one with \"Save this connection\" ticked (or save the open one above), then give people access here." }),
        el("button", { type: "button", class: "btn-primary small", "data-go-to": "connections", text: "Connect a database" })));
      return;
    }
    list.replaceChildren(...data.connections.map(c => {
      const seeing = c.people.filter(p => p.can_use).length;
      return el("article", { class: "admin-card access-card" },
        el("div", { class: "card-head" },
          el("div", {}, el("h2", { text: c.name }), el("p", { class: "meta", text: `${c.db_type}${c.database ? " · " + c.database : ""} · connected by ${c.owner || "?"}${c.created_at ? " on " + fmtDate(c.created_at) : ""}` })),
          el("div", { class: "access-summary" }, el("span", { class: "count-chip", text: `${seeing} can use` }),
            el("span", { class: "count-chip", text: `${c.people.filter(p => p.can_ask).length} can ask` }),
            el("span", { class: "count-chip", text: `${c.people.filter(p => p.can_manage).length} can manage` }))),
        grantForm(c), roleGrants(c), peopleTable(c));
    }));
  }

  document.addEventListener("workspace-page", (e) => {
    if (e.detail === "overview") loadOverviewList();
    if (e.detail === "access" && $("tab-access")) loadAccess();
  });
  // the page shown at load (e.g. #overview) gets its data too
  const first = document.querySelector(".tab-btn.active")?.dataset.tab;
  if (first === "overview") loadOverviewList();
  if (first === "access" && $("tab-access")) loadAccess();
})();
