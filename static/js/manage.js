/* Data dictionary, approvals, administration and account screens. Every value that comes from a database, a user or the server
   is inserted with textContent (via el()); authorization is enforced by the backend and the UI only hides what the user cannot do. */
(function () {
  const $ = (id) => document.getElementById(id);
  let me = null;
  let dict = null;

  async function getJson(url) {
    const r = await apiFetch(url);
    let data = {};
    try { data = await r.json(); } catch (_e) { data = { ok: false, error: `Request failed (HTTP ${r.status})` }; }
    return { status: r.status, data };
  }

  async function del(url) {
    const r = await apiFetch(url, { method: "DELETE" });
    let data = {};
    try { data = await r.json(); } catch (_e) { data = { ok: false }; }
    return { status: r.status, data };
  }

  const can = (perm) => !!(me && me.permissions.includes(perm));
  const canReview = () => me?.workspace_role === "expert" && can("feedback:submit");
  const roleNames = { user: "Normal User", expert: "SQL Expert", admin: "Admin" };
  const setStatus = (node, text, ok) => { node.textContent = text || ""; node.className = "status " + (ok === false ? "error" : ok ? "ok" : ""); };
  const STATE_LABEL = { confirmed: "Confirmed", confident: "AI suggestion · confident", possible: "AI suggestion · possible",
                        ambiguous: "Ambiguous", unknown: "Unknown" };
  const badge = (state) => el("span", { class: `badge st-${state}`, text: STATE_LABEL[state] || state });
  const pct = (c) => (c === null || c === undefined ? "" : `${Math.round(Number(c) * 100)}%`);

  async function loadSchemaDetails() {
    if (!state.connected || !can("schema:view")) return;
    const conversation = state.activeConversationId;
    const { data } = await getJson("/api/dictionary");
    if (!data.ok || !state.connected || state.activeConversationId !== conversation) return;
    state.schemaTypes = new Map(data.tables.map(t => [t.table, new Map(t.columns.map(c => [c.column, c.type]))]));
    renderSchema(state.tables || []);

    const columns = new Map((state.tables || []).map(t => [t.table, new Set(t.columns)]));
    const relations = data.relationships.filter(rel => columns.get(rel.child_table)?.has(rel.child_column)
      && columns.get(rel.parent_table)?.has(rel.parent_column));
    const list = $("schema-relations-list");
    list.replaceChildren(...relations.map(rel => el("div", { class: "rel-row" },
      el("span", { class: "mono", text: rel.child_table + "." + rel.child_column + " → " + rel.parent_table + "." + rel.parent_column }),
      el("span", { class: "badge", text: rel.status === "declared" ? "Foreign key" : rel.status }))));
    $("schema-relationships").classList.toggle("hidden", !relations.length);
  }

  // ---------------------------------------------------------------- data dictionary
  async function loadDictionary() {
    const empty = $("dict-empty");
    if (!state.connected) { empty.classList.remove("hidden"); $("dict-tables").innerHTML = ""; $("dict-rels").innerHTML = ""; return; }
    empty.textContent = "Loading what DataPilot understood…";
    empty.classList.remove("hidden");
    const { status, data } = await getJson("/api/dictionary");
    if (!data.ok) { empty.textContent = data.error || `Could not load the dictionary (HTTP ${status}).`; return; }
    dict = data;
    if (data.index && data.index.state && data.index.state !== "ready") {
      empty.textContent = "DataPilot is still learning this database; meanings appear when indexing finishes.";
    } else {
      empty.classList.add("hidden");
    }
    renderDictionary();
  }

  function matches(t, q) {
    if (!q) return true;
    q = q.toLowerCase();
    return t.table.toLowerCase().includes(q) || (t.meaning || "").toLowerCase().includes(q) ||
      t.columns.some(c => c.column.toLowerCase().includes(q) || (c.meaning || "").toLowerCase().includes(q));
  }

  function renderDictionary() {
    if (!dict) return;
    const filter = $("dict-filter").value;
    const q = $("dict-search").value.trim();
    const counts = $("dict-counts");
    counts.innerHTML = "";
    Object.entries(dict.counts || {}).forEach(([s, n]) => counts.appendChild(el("span", { class: `count st-${s}` }, badge(s), ` ${n}`)));
    if (dict.stale_confirmations && dict.stale_confirmations.length) {
      counts.appendChild(el("span", { class: "count warn", text: `${dict.stale_confirmations.length} confirmation(s) refer to objects that no longer exist and are ignored` }));
    }
    const list = $("dict-tables");
    list.innerHTML = "";
    const shown = dict.tables.filter(t => matches(t, q) && (filter === "all" || (filter === "confirmed" ? t.state === "confirmed"
      : ["ambiguous", "unknown", "possible"].includes(t.state) || t.columns.some(c => ["ambiguous", "unknown", "possible"].includes(c.state)) || t.pending)));
    if (!shown.length) list.appendChild(el("div", { class: "manage-empty", text: filter === "review" ? "Nothing needs review." : "No tables match." }));
    shown.forEach(t => list.appendChild(tableCard(t)));
    renderRelationships();
  }

  function meaningEditor(obj, entry, onDone) {
    const input = el("input", { type: "text", value: "", "aria-label": "Correct meaning", placeholder: "Enter the correct meaning" });
    const status = el("span", { class: "meta" });
    const accept = el("button", { type: "button", class: "btn-secondary small", text: "Confirm suggestion" });
    const correct = el("button", { type: "button", class: "btn-primary small", text: "Save correction" });
    const canAccept = entry.meaning && !/^unclear/i.test(entry.meaning) && entry.state !== "confirmed";
    if (!canAccept) accept.classList.add("hidden");
    const submit = async (meaning) => {
      accept.disabled = correct.disabled = true;
      const { status: code, data } = await postJson("/api/dictionary/confirm", { object: obj, meaning, scope: $("dict-scope").value });
      if (code === 202) status.textContent = "Sent for independent approval; it is used only after approval.";
      else if (data.ok) status.textContent = "Confirmed. Re-indexing with the confirmed meaning…";
      else status.textContent = data.error || "Could not save.";
      accept.disabled = correct.disabled = false;
      if (data.ok) setTimeout(() => { onDone && onDone(); refreshApprovalsCount(); }, 1200);
    };
    accept.addEventListener("click", () => submit(""));
    correct.addEventListener("click", () => { if (input.value.trim()) submit(input.value.trim()); else input.focus(); });
    const alts = (entry.alternatives || []).filter(a => typeof a === "string" && a);
    const altRow = alts.length ? el("div", { class: "alt-row" }, el("span", { class: "meta", text: "Other readings:" }),
      alts.slice(0, 4).map(a => el("button", { type: "button", class: "chip", text: a, onclick: () => { input.value = a; input.focus(); } }))) : null;
    return el("div", { class: "meaning-editor" }, altRow, el("div", { class: "editor-row" }, input, correct, accept), status);
  }

  function provenance(c) {
    if (!c) return null;
    const when = c.confirmed_at ? new Date(c.confirmed_at).toLocaleString() : "";
    return el("div", { class: "provenance", text: `Confirmed (${c.action || "confirmed"}, ${c.scope} scope, approval #${c.approval_id}, ${when})` +
      (c.auto_meaning ? ` · the AI had suggested: "${c.auto_meaning}"` : "") });
  }

  function pendingNote(p) {
    return p ? el("div", { class: "pending-note", text: `Waiting for approval #${p.approval_id} (${p.impact} impact, ${p.scope} scope): "${(p.proposed || {}).text || ""}"` }) : null;
  }

  function tableCard(t) {
    const body = el("div", { class: "dict-body hidden" });
    const head = el("button", { type: "button", class: "dict-head", "aria-expanded": "false" },
      el("div", { class: "dict-name" }, el("span", { class: "tname", text: t.table }), badge(t.state),
        t.confidence !== null && t.confidence !== undefined && t.state !== "confirmed" ? el("span", { class: "meta", text: `confidence ${pct(t.confidence)}` }) : null,
        t.row_count !== null && t.row_count !== undefined ? el("span", { class: "meta", text: `${Number(t.row_count).toLocaleString()} rows` }) : null),
      el("div", { class: "dict-meaning", text: t.meaning || "No meaning inferred yet" }));
    head.addEventListener("click", () => {
      const collapsed = body.classList.toggle("hidden");
      head.setAttribute("aria-expanded", String(!collapsed));
    });
    if (t.evidence && t.evidence.length) body.appendChild(el("details", { class: "evidence" }, el("summary", { text: "Evidence" }),
      el("ul", {}, t.evidence.map(e => el("li", { text: String(e) })))));
    body.appendChild(provenance(t.confirmed) || el("span"));
    body.appendChild(pendingNote(t.pending) || el("span"));
    if (canReview()) body.appendChild(meaningEditor(`table:${t.table}`, t, loadDictionary));
    const cols = el("table", { class: "dict-cols" }, el("thead", {}, el("tr", {}, ["Column", "Type", "Meaning", "Status", ""].map(h => el("th", { text: h })))));
    const tb = el("tbody");
    t.columns.forEach(c => {
      const action = el("td");
      const editorRow = el("tr", { class: "hidden" }, el("td", { colspan: "5" }));
      if (canReview()) action.appendChild(el("button", { type: "button", class: "btn-link", text: "Review", onclick: () => {
        if (!editorRow.firstChild.firstChild) editorRow.firstChild.appendChild(meaningEditor(`column:${t.table}.${c.column}`, c, loadDictionary));
        editorRow.classList.toggle("hidden");
      } }));
      tb.appendChild(el("tr", {}, el("td", { class: "mono", text: c.column }), el("td", { class: "meta", text: c.type || "" }),
        el("td", {}, el("div", { text: c.meaning || "—" }), provenance(c.confirmed), pendingNote(c.pending)), el("td", {}, badge(c.state)), action));
      tb.appendChild(editorRow);
    });
    cols.appendChild(tb);
    body.appendChild(el("details", { class: "cols-wrap" }, el("summary", { text: `${t.columns.length} columns` }), cols));
    return el("div", { class: `dict-card st-${t.state}` }, head, body);
  }

  function renderRelationships() {
    const box = $("dict-rels");
    box.innerHTML = "";
    const rels = (dict && dict.relationships) || [];
    if (!rels.length) { box.appendChild(el("div", { class: "manage-empty", text: "No relationships discovered." })); return; }
    const STATUS = { declared: "Declared foreign key", inferred: "AI-inferred", confirmed: "Confirmed", rejected: "Rejected" };
    rels.forEach(r => {
      const out = el("span", { class: "meta" });
      const decide = async (decision) => {
        const { status, data } = await postJson("/api/dictionary/relationship", { ...r, decision, scope: $("dict-scope").value });
        out.textContent = status === 202 ? "Sent for independent approval." : data.ok ? "Saved." : (data.error || "Could not save.");
        if (data.ok) refreshApprovalsCount();
      };
      const actions = canReview() && r.kind !== "verified" && !r.pending ? [
        el("button", { type: "button", class: "btn-secondary small", text: "Confirm", onclick: () => decide("confirm") }),
        el("button", { type: "button", class: "btn-secondary small", text: "Reject", onclick: () => decide("reject") })] : [];
      box.appendChild(el("div", { class: `rel-row rs-${r.status}` },
        el("span", { class: "mono", text: `${r.child_table}.${r.child_column} → ${r.parent_table}.${r.parent_column}` }),
        el("span", { class: `badge rs-${r.status}`, text: STATUS[r.status] || r.status }),
        r.confidence !== null && r.confidence !== undefined && r.status === "inferred" ? el("span", { class: "meta", text: pct(r.confidence) }) : null,
        r.pending ? el("span", { class: "pending-note", text: `waiting for approval #${r.pending.approval_id}` }) : null, ...actions, out));
      // Evidence for the reviewer (maker and checker): what the data shows, its gaps, and what it does NOT establish. Text nodes only.
      const facts = [].concat(r.cardinality ? [`cardinality: ${r.cardinality}`] : [], r.tier ? [`tier: ${r.tier}`] : [],
        r.evidence || [], r.data_quality || [], (r.risks || []).map(x => `risk: ${x}`),
        r.kind === "verified" ? [] : ["structural evidence only: the business meaning of this link is not established by the data"]);
      if (facts.length) box.appendChild(el("details", { class: "evidence" }, el("summary", { text: "Evidence" }),
        el("ul", {}, facts.map(e => el("li", { text: String(e) })))));
    });
  }

  // ---------------------------------------------------------------- approvals
  async function refreshApprovalsCount() {
    const chip = $("approvals-count");
    if (!chip || !canReview()) return;
    const { data } = await getJson("/api/approvals?state=awaiting_confirmation");
    const n = data.ok ? data.approvals.filter(a => a.maker_id !== (me && me.user.id)).length : 0;
    chip.textContent = n ? String(n) : "";
    chip.classList.toggle("hidden", !n);
  }

  async function loadApprovals() {
    const box = $("appr-list");
    box.innerHTML = "";
    box.appendChild(el("div", { class: "manage-empty", text: "Loading…" }));
    const { data } = await getJson(`/api/approvals?state=${encodeURIComponent($("appr-filter").value)}`);
    box.innerHTML = "";
    if (!data.ok) { box.appendChild(el("div", { class: "status error", text: data.error || "Could not load approvals." })); return; }
    if (!data.approvals.length) { box.appendChild(el("div", { class: "manage-empty", text: "Nothing here." })); return; }
    data.approvals.forEach(a => {
      const mine = a.maker_id === me.user.id;
      const required = a.impact === "high" ? "feedback:approve_high_impact"
        : a.scope === "user" ? "feedback:approve" : "learning:manage";
      const comment = el("input", { type: "text", "aria-label": "Decision comment", placeholder: "Comment (optional)" });
      const out = el("span", { class: "meta" });
      const decide = async (verb) => {
        const { data: d } = await postJson(`/api/approvals/${a.id}/${verb}`, { comment: comment.value });
        out.textContent = d.ok ? `Done: ${d.approval.state}` : (d.error || "Not allowed.");
        if (d.ok) { loadApprovals(); refreshApprovalsCount(); }
      };
      const proposed = a.proposed || {};
      const detail = proposed.sql || proposed.text || [proposed.child_table, proposed.child_column].filter(Boolean).join(".") +
        (proposed.parent_table ? ` → ${proposed.parent_table}.${proposed.parent_column}` : "");
      const actions = a.state === "awaiting_confirmation" ? (mine
        ? [el("span", { class: "meta", text: "You proposed this; another authorised person must decide." })]
        : canReview() && can(required) ? [comment, el("button", { type: "button", class: "btn-primary small", text: "Approve", onclick: () => decide("approve") }),
           el("button", { type: "button", class: "btn-secondary small", text: "Reject", onclick: () => decide("reject") })] : [])
        : a.state === "approved" && canReview() && (can("learning:manage") || (mine && a.scope === "user")) ? [el("button", { type: "button", class: "btn-secondary small", text: "Revoke", onclick: async () => {
            const { data: d } = await postJson(`/api/approvals/${a.id}/revoke`, { reason: comment.value || "revoked from the approvals screen", restore_previous: true });
            out.textContent = d.ok ? "Revoked." : (d.error || "Not allowed.");
            if (d.ok) loadApprovals();
          } }), comment] : [];
      box.appendChild(el("div", { class: "appr-card" },
        el("div", { class: "appr-head" }, el("span", { class: "badge", text: String(a.kind).replace(/_/g, " ") }),
          el("span", { class: `badge imp-${a.impact}`, text: `${a.impact} impact` }), el("span", { class: "meta", text: `${a.scope} scope · #${a.id} · ${a.state.replace(/_/g, " ")}` }),
          el("span", { class: "meta", text: new Date(a.created_at).toLocaleString() })),
        el("div", { class: "appr-subject", text: a.subject }),
        detail ? el("pre", { class: "sql-box", text: detail }) : null,
        a.original_question ? el("div", { class: "meta", text: `From the question: "${a.original_question}"` }) : null,
        a.decision_comment ? el("div", { class: "meta", text: `Decision note: ${a.decision_comment}` }) : null,
        el("div", { class: "proposal-actions" }, ...actions, out)));
    });
  }

  // ---------------------------------------------------------------- admin
  async function loadAdmin() {
    $("admin-tenant").textContent = me.tenant ? `Organisation: ${me.tenant.name}` : "Platform administration";
    const jobs = [loadStatus()];
    if (can("user:manage")) jobs.push(loadUsers());
    if (can("tenant:manage")) jobs.push(loadSettings());
    if (can("audit:read")) jobs.push(loadAudit());
    await Promise.all(jobs);
  }

  async function loadStatus() {
    const box = $("admin-status");
    const { status, data } = await getJson("/api/health");
    box.innerHTML = "";
    Object.entries(data.checks || {}).forEach(([k, v]) => box.appendChild(el("span", { class: `badge ${v === "ok" ? "st-confirmed" : "st-ambiguous"}`, text: `${k.replace(/_/g, " ")}: ${v}` })));
    if (data.llm) box.appendChild(el("span", { class: `badge ${data.llm.configured ? "st-confirmed" : "st-possible"}`,
      text: `AI provider (${data.llm.provider}): ${data.llm.configured ? "configured" : "not configured - answers need an LLM key"}` }));
    if (status >= 500) box.appendChild(el("span", { class: "status error", text: "One or more services are failing." }));
    if (can("security:manage")) {
      const m = await getJson("/api/admin/metrics");
      if (m.data.ok) {
        const llm = m.data.llm || {};
        $("admin-metrics").textContent = `LLM calls ${llm.calls || 0} · failures ${llm.failures || 0} · retries ${llm.retries || 0} · rate-limited requests ${m.data.rate_limited || 0}`;
      }
    }
  }

  let roles = [];
  // Access level -> the standard roles behind it. Changing a level swaps only these roles; any other role a person has stays.
  const LEVEL_ROLES = { user: ["business_user"], expert: ["data_engineer", "data_analyst"], admin: ["bank_admin"] };
  const levelOf = rs => rs.some(n => ["bank_admin", "security_admin", "platform_admin"].includes(n)) ? "admin"
    : rs.some(n => ["data_engineer", "data_analyst", "data_steward"].includes(n)) ? "expert" : "user";
  async function loadUsers() {
    const box = $("admin-users");
    const [u, r] = await Promise.all([getJson("/api/admin/users"), can("role:manage") ? getJson("/api/admin/roles") : Promise.resolve({ data: { ok: false } })]);
    // only roles whose permissions the administrator holds can be granted (the backend enforces the same rule)
    roles = r.data.ok ? r.data.roles.filter(x => (x.permissions || []).every(p => me.permissions.includes(p))).map(x => x.name) : [];
    // People are given an access level (Normal User / SQL Expert / Admin), not individual roles. A level is offered only when the
    // administrator may grant every role behind it (the backend enforces the same rule).
    const grantable = level => LEVEL_ROLES[level].every(n => roles.includes(n));
    const sel = $("nu-role");
    sel.innerHTML = "";
    Object.entries(roleNames).filter(([v]) => grantable(v)).forEach(([v, label]) => sel.appendChild(el("option", { value: v, text: label })));
    $("admin-user-form").classList.toggle("hidden", !sel.options.length);
    box.innerHTML = "";
    if (!u.data.ok) { box.appendChild(el("div", { class: "status error", text: u.data.error || "Not allowed." })); return; }
    const tbl = el("table", {}, el("thead", {}, el("tr", {}, ["User", "Email", "Access level", "Status", ""].map(h => el("th", { text: h })))));
    const tb = el("tbody");
    u.data.users.forEach(x => {
      const status = $("admin-users-status");
      const current = levelOf(x.roles);
      const levelSel = el("select", { class: "level-select", "aria-label": "Access level for " + x.username },
        Object.entries(roleNames).map(([v, label]) => el("option", { value: v, text: label, selected: v === current, disabled: v !== current && !grantable(v) })));
      // the level can be changed only while the account is deactivated (the server enforces the same rule)
      levelSel.disabled = x.id === me.user.id || !can("role:assign") || x.active;
      levelSel.title = x.id === me.user.id ? "You cannot change your own access level"
        : x.active ? "Deactivate the account first to change its access level" : "";
      levelSel.addEventListener("change", async () => {
        const target = levelSel.value;
        levelSel.disabled = true;
        const { data } = await postJson(`/api/admin/users/${x.id}/level`, { level: target });
        setStatus(status, data.ok ? `${x.username} is now ${roleNames[target]}. Activate the account again when you are ready.`
          : (data.error || "Not allowed."), data.ok);
        loadUsers();
      });
      const levelCell = el("div", { class: "level-cell" }, levelSel,
        x.active && x.id !== me.user.id && can("role:assign") ? el("span", { class: "level-hint", text: "Deactivate to change" }) : null);
      const toggle = x.id === me.user.id ? el("span", { class: "meta", text: "you" }) : el("button", { type: "button", class: "btn-secondary small",
        text: x.active ? "Deactivate" : "Activate", onclick: async () => {
          const { data } = await postJson(`/api/admin/users/${x.id}/active`, { active: !x.active });
          setStatus(status, data.ok ? "Updated; the user's sessions were revoked." : (data.error || "Not allowed."), data.ok);
          loadUsers();
        } });
      const pic = el("i", { class: "avatar avatar-sm", "aria-hidden": "true" },
        x.avatar_version ? el("img", { src: `/api/admin/users/${x.id}/avatar?v=${x.avatar_version}`, alt: "" }) : (x.username || "?").charAt(0).toUpperCase());
      const reset = x.id === me.user.id ? null : el("button", { type: "button", class: "btn-secondary small", text: "Reset password",
        title: x.active ? "Email a password reset link to " + (x.email || "this account") : "Activate the account first", disabled: !x.active,
        onclick: async (e) => {
          const ok = window.DataPilotConfirm ? await window.DataPilotConfirm({ title: `Send a password reset to ${x.username}?`,
            body: `An email with a one-time link goes to ${x.email}. You will not see the link. The current password keeps working until they set a new one.`,
            confirmText: "Send email" }) : confirm(`Send a password reset email to ${x.email}?`);
          if (!ok) return;
          e.target.disabled = true;
          const { data } = await postJson(`/api/admin/users/${x.id}/password-reset`, {});
          setStatus(status, data.message || data.error || "Not allowed.", !!data.ok);
          e.target.disabled = false;
        } });
      tb.appendChild(el("tr", {}, el("td", {}, el("span", { class: "user-cell" }, pic, el("span", { text: x.username }))), el("td", { class: "meta", text: x.email || "" }),
        el("td", {}, levelCell), el("td", {}, el("span", { class: `badge ${x.active ? "st-confirmed" : "st-unknown"}`, text: x.active ? "active" : "inactive" })),
        el("td", {}, el("div", { class: "row-actions" }, toggle, reset))));
    });
    tbl.appendChild(tb);
    box.appendChild(tbl);
  }

  async function loadSettings() {
    const { data } = await getJson("/api/admin/settings");
    if (!data.ok) { setStatus($("admin-settings-status"), data.error || "Not allowed.", false); return; }
    const s = data.settings || {};
    $("st-mfa").checked = !!s.mfa_required;
    $("st-ai").checked = !!s.ai_send_results;
    $("st-retention").value = s.retention_days || "";
  }

  async function loadAudit() {
    const box = $("admin-audit");
    const { data } = await getJson("/api/audit?limit=50");
    box.innerHTML = "";
    if (!data.ok) { box.appendChild(el("div", { class: "status error", text: data.error || "Not allowed." })); return; }
    data.events.slice().reverse().forEach(e => box.appendChild(el("div", { class: `audit-row risk-${e.risk || "low"}` },
      el("span", { class: "meta", text: e.at || e.ts || "" }), el("span", { class: "mono", text: e.event || e.type || "" }),
      el("span", { text: [e.action, e.decision, e.outcome].filter(Boolean).join(" · ") }), el("span", { class: "meta", text: e.resource || "" }))));
  }

  // ---------------------------------------------------------------- account
  function renderAccount() {
    $("acct-summary").textContent = "Manage sign-in and review your workspace access.";
    const details = [
      ["Username", me.user.username],
      ["Email", me.user.email || "Unavailable"],
      ["Workspace", me.tenant?.name || "Platform"],
      ["Access level", roleNames[me.workspace_role]],
    ];
    $("acct-profile").replaceChildren(...details.map(([label, value]) =>
      el("div", {}, el("dt", { text: label }), el("dd", { text: value }))));
    const roleBox = $("acct-roles");
    roleBox.innerHTML = "";
    me.roles.forEach(r => roleBox.appendChild(el("span", { class: "chip", text: r })));
    roleBox.appendChild(el("details", {}, el("summary", { text: `${me.permissions.length} permissions` }), el("div", { class: "chip-list" }, me.permissions.map(p => el("span", { class: "chip faint", text: p })))));
    $("mfa-state").textContent = me.user.mfa_enabled ? "Two-factor sign-in is on. To reset it, ask a security administrator."
      : "Two-factor sign-in is off. Turn it on to protect your account with an authenticator app.";
    $("mfa-start").classList.toggle("hidden", !!me.user.mfa_enabled);
  }

  function loadPage(page) {
    const load = {
      schema: loadSchemaDetails,
      dictionary: loadDictionary, approvals: loadApprovals, admin: loadAdmin, account: renderAccount,
    };
    if (Object.hasOwn(load, page)) load[page]();
  }

  function wire() {
    $("dict-filter").addEventListener("change", renderDictionary);
    $("dict-search").addEventListener("input", renderDictionary);
    $("appr-filter").addEventListener("change", loadApprovals);
    $("appr-refresh").addEventListener("click", loadApprovals);
    document.addEventListener("workspace-page", e => loadPage(e.detail));
    $("admin-user-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const { data } = await postJson("/api/admin/users", { username: $("nu-name").value.trim(), email: $("nu-email").value.trim(), password: $("nu-pass").value,
                                                              roles: LEVEL_ROLES[$("nu-role").value] || [] });
      setStatus($("admin-users-status"), data.ok ? "User created." : (data.error || "Not allowed."), data.ok);
      if (data.ok) { e.target.reset(); loadUsers(); }
    });
    $("admin-settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = { mfa_required: $("st-mfa").checked, ai_send_results: $("st-ai").checked };
      if ($("st-retention").value) body.retention_days = Number($("st-retention").value);
      const { data } = await postJson("/api/admin/settings", body);
      setStatus($("admin-settings-status"), data.ok ? "Settings saved." : (data.error || "Not allowed."), data.ok);
    });
    $("audit-verify").addEventListener("click", async () => {
      const { data } = await getJson("/api/audit/verify");
      $("audit-verify-result").textContent = data.ok ? (data.verification.ok ? `Intact: ${data.verification.checked || data.verification.events || ""} events verified`
        : "TAMPERING DETECTED - contact your security team") : (data.error || "Not allowed.");
    });
    $("pw-change-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const status = $("pw-change-status");
      const cur = $("pw-current").value, p1 = $("pw-new").value, p2 = $("pw-new2").value;
      if (!cur || p1.length < 8) { setStatus(status, "Enter your current password and a new one of at least 8 characters.", false); return; }
      if (p1 !== p2) { setStatus(status, "The two new passwords do not match.", false); return; }
      const button = e.currentTarget.querySelector("button[type=submit]");
      button.disabled = true;
      setStatus(status, "Saving...");
      try {
        const { data } = await postJson("/api/auth/password/change", { current_password: cur, new_password: p1 });
        setStatus(status, data.ok ? data.message : (data.error || "The password could not be changed."), !!data.ok);
        if (data.ok) e.currentTarget.reset();
      } finally {
        button.disabled = false;
      }
    });
    $("mfa-start").addEventListener("click", async () => {
      const { data } = await postJson("/api/auth/mfa/enroll/start", {});
      if (!data.ok) { setStatus($("mfa-status"), data.error, false); return; }
      $("mfa-enrol").classList.remove("hidden");
      $("mfa-secret").textContent = data.secret;
      const qr = $("mfa-qr");
      qr.innerHTML = "";
      const img = el("img", { alt: "Authenticator QR code", src: "data:image/svg+xml;charset=utf-8," + encodeURIComponent(data.qr_svg) });
      qr.appendChild(img);
    });
    $("mfa-confirm-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const { data } = await postJson("/api/auth/mfa/enroll/confirm", { code: $("mfa-code").value.trim() });
      if (!data.ok) { setStatus($("mfa-status"), data.error, false); return; }
      $("mfa-enrol").classList.add("hidden");
      $("mfa-codes").classList.remove("hidden");
      $("mfa-codes-list").textContent = data.recovery_codes.join("\n");
      setStatus($("mfa-status"), "Two-factor sign-in is now on.", true);
      me.user.mfa_enabled = true;
      $("mfa-start").classList.add("hidden");
    });
  }

  async function init() {
    const { data } = await getJson("/api/me");
    if (!data.ok) return;
    me = data;
    $("admin-users-card").classList.toggle("hidden", !can("user:manage"));
    $("admin-conns-card")?.classList.toggle("hidden", !can("connection:manage"));
    $("admin-settings-card").classList.toggle("hidden", !can("tenant:manage"));
    $("admin-audit-card").classList.toggle("hidden", !can("audit:read"));
    $("audit-verify").classList.toggle("hidden", !can("audit:verify"));
    $("dict-scope").querySelectorAll("option").forEach(o => { if (o.value !== "user" && !(can("feedback:approve") || can("learning:manage"))) o.remove(); });
    wire();
    loadPage(document.querySelector(".tab-btn.active").dataset.tab);
    refreshApprovalsCount();
  }

  window.DPManage = { refreshApprovalsCount, loadDictionary, loadSchemaDetails };
  init();
})();
