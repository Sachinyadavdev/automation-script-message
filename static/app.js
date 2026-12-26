(() => {
  "use strict";

  const state = {
    config: {},
    stats: {},
    contacts: [],
    resumes: [],
    template: null,
    playwrightAvailable: false,
    filterStatus: "all",
    search: "",
    page: 1,
    pageSize: 50,
    totalContacts: 0,
    totalPages: 1,
    connStats: {},
    connRequests: [],
    connFilterStatus: "all",
    connSearch: "",
    connPage: 1,
    connPageSize: 50,
    connTotal: 0,
    connTotalPages: 1,
    activeModalContact: null,
    pollTimer: null,
    wasRunning: false,
  };

  function esc(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function toast(message, kind = "info") {
    const container = document.getElementById("toast-container");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => el.remove(), 3600);
  }

  async function api(url, options = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `Request failed (${res.status})`);
    }
    return data;
  }

  function statusPill(status) {
    const map = {
      pending: "pill-blue",
      drafted: "pill-amber",
      sent: "pill-green",
      accepted: "pill-green",
      already_connected: "pill-info",
      already_pending: "pill-amber",
      skipped: "pill-muted",
      failed: "pill-red",
    };
    const label = String(status || "").replaceAll("_", " ");
    return `<span class="pill ${map[status] || "pill-muted"}">${esc(label)}</span>`;
  }

  function openModal(id) {
    document.getElementById(id).classList.remove("hidden");
  }
  function closeModal(id) {
    document.getElementById(id).classList.add("hidden");
  }

  function switchTab(tabName) {
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${tabName}`));
    if (tabName === "draft") {
      populatePreviewSelect();
      refreshLivePreview();
    } else if (tabName === "connect") {
      loadConnectionRequests();
    } else if (tabName === "settings") {
      loadResumesForSettings();
    } else if (tabName === "logs") {
      loadLogs();
    }
  }

  function renderStats() {
    const s = state.stats || {};
    document.getElementById("stat-total").textContent = s.total ?? 0;
    document.getElementById("stat-pending").textContent = s.pending ?? 0;
    document.getElementById("stat-drafted").textContent = s.drafted ?? 0;
    document.getElementById("stat-sent").textContent = s.sent ?? 0;
    document.getElementById("stat-skipped").textContent = s.skipped ?? 0;
    document.getElementById("stat-failed").textContent = s.failed ?? 0;

    const limit = state.config.daily_limit || 0;
    document.getElementById("quota-pill").textContent =
      `Today: ${s.sent_today ?? 0} / ${limit > 0 ? limit : "∞"}`;

    document.querySelectorAll(".stat-card[data-filter]").forEach((c) => {
      c.classList.toggle("active", c.dataset.filter === state.filterStatus);
    });
  }

  function renderPlaywrightStatus() {
    const badge = document.getElementById("pw-pill");
    const box = document.getElementById("pw-status-box");
    const btnLogin = document.getElementById("btn-pw-login");
    const btnRun = document.getElementById("btn-start-playwright");

    if (state.playwrightAvailable) {
      badge.textContent = "Playwright: Ready";
      badge.className = "pill pill-green";
      box.innerHTML = "<strong>Playwright is installed.</strong> Click <em>Open LinkedIn Login Window</em> once to sign in and save your browser session locally.";
      btnLogin.disabled = false;
      btnRun.disabled = false;
    } else {
      badge.textContent = "Playwright: Not installed";
      badge.className = "pill pill-amber";
      box.innerHTML = "<strong>Playwright is optional.</strong> Assisted mode (Copy &amp; Open) works right now with zero installs. To enable browser automation, run:<br><code>pip install playwright &amp;&amp; playwright install chromium</code>";
      btnLogin.disabled = true;
      btnRun.disabled = false; // Show friendly error toast on click
    }
  }

  function renderContacts() {
    const tbody = document.getElementById("contacts-tbody");
    if (!state.contacts.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-state">No contacts match this view. Import your CSV/XLSX or click <strong>Load Sample</strong>.</td></tr>`;
      return;
    }

    tbody.innerHTML = state.contacts
      .map((c) => {
        const srcBadge =
          c.preview_source === "custom_message"
            ? `<span class="pill pill-info">custom</span>`
            : `<span class="pill pill-muted">template</span>`;
        const validBadge = c.preview_valid
          ? `<span class="pill pill-green">ready</span>`
          : `<span class="pill pill-red">missing: ${esc((c.preview_missing || []).join(", ") || "check")}</span>`;
        const errHtml = c.last_error ? `<div class="error-note">${esc(c.last_error)}</div>` : "";
        const roleLine = [c.position, c.company].filter(Boolean).join(" @ ") || "—";
        const targetLine = c.target_role ? `<div class="muted">Target: ${esc(c.target_role)}</div>` : "";
        const flagPill = c.is_flagged
          ? `<span class="pill pill-flag" title="${esc(c.flag_reason || "Flagged")}">⚑ ${esc(c.flag_reason || "Flagged")}</span>`
          : "";
        const isFollowing = c.follow_status === "followed" || c.follow_status === "already_following";
        const followPill = isFollowing ? `<span class="pill pill-info">Following</span>` : "";

        return `
          <tr data-id="${c.id}">
            <td>
              <div class="contact-name">${esc(c.full_name || "Unnamed")}</div>
              <a class="contact-link" href="${esc(c.profile_url)}" target="_blank" rel="noopener">Open profile ↗</a>
              ${flagPill || followPill ? `<div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:4px;">${flagPill}${followPill}</div>` : ""}
            </td>
            <td>
              <div>${esc(roleLine)}</div>
              ${targetLine}
            </td>
            <td>
              <div style="display:flex;gap:5px;flex-wrap:wrap;margin-bottom:4px;">${srcBadge}${validBadge}</div>
              <div class="muted">${esc((c.preview_message || "").slice(0, 72))}${(c.preview_message || "").length > 72 ? "…" : ""}</div>
              ${errHtml}
            </td>
            <td>
              ${statusPill(c.status)}
              ${c.sent_at ? `<div class="muted" style="margin-top:4px;">${esc(c.sent_at.slice(0, 10))}</div>` : ""}
            </td>
            <td class="col-actions">
              <div class="row-actions">
                <button class="btn btn-primary btn-sm" data-act="open" data-id="${c.id}" title="Copy message & open LinkedIn">Copy &amp; Open</button>
                <button class="btn btn-secondary btn-sm" data-act="preview" data-id="${c.id}">Preview</button>
                ${!isFollowing ? `<button class="btn btn-secondary btn-sm" data-act="follow" data-id="${c.id}">Follow</button>` : ""}
                <button class="btn btn-secondary btn-sm${c.is_flagged ? " btn-flagged" : ""}" data-act="flag" data-id="${c.id}">${c.is_flagged ? "⚑ Flagged" : "Flag"}</button>
                ${c.status !== "sent" ? `<button class="btn btn-secondary btn-sm" data-act="sent" data-id="${c.id}">Sent</button>` : ""}
                ${c.status === "pending" ? `<button class="btn btn-ghost btn-sm" data-act="skip" data-id="${c.id}">Skip</button>` : ""}
                <button class="btn btn-ghost btn-sm" data-act="delete" data-id="${c.id}" title="Delete">×</button>
              </div>
            </td>
          </tr>
        `;
      })
      .join("");

    renderPagination();
  }

  function renderPagination() {
    const info = document.getElementById("pagination-info");
    const pageEl = document.getElementById("pagination-page");
    const prevBtn = document.getElementById("btn-page-prev");
    const nextBtn = document.getElementById("btn-page-next");
    if (!info) return;

    const total = state.totalContacts || 0;
    if (total === 0) {
      info.textContent = "Showing 0 contacts";
    } else {
      const start = (state.page - 1) * state.pageSize + 1;
      const end = Math.min(total, start + state.contacts.length - 1);
      info.textContent = `Showing ${start.toLocaleString()}–${end.toLocaleString()} of ${total.toLocaleString()} contacts`;
    }
    pageEl.textContent = `Page ${state.page} / ${state.totalPages}`;
    prevBtn.disabled = state.page <= 1;
    nextBtn.disabled = state.page >= state.totalPages;
  }

  function getSendBehavior(cfg) {
    if (cfg.draft_only) return "draft";
    if (cfg.confirm_before_send) return "review";
    return "auto";
  }

  function updateRunButtonLabel() {
    const btnRun = document.getElementById("btn-start-playwright");
    if (!btnRun) return;
    const behavior = getSendBehavior(state.config || {});
    if (behavior === "draft") {
      btnRun.textContent = "Run Playwright (Draft Only)";
    } else if (behavior === "auto") {
      btnRun.textContent = "Run Playwright (Auto-Send)";
    } else {
      btnRun.textContent = "Run Playwright (Review)";
    }
    const btnConn = document.getElementById("btn-start-connect");
    if (btnConn) {
      btnConn.textContent =
        behavior === "review" ? "Send Requests (Review)" : "Send Requests (Auto)";
    }
  }

  function populateDefaultResumeSelect() {
    const sel = document.getElementById("cfg-default-resume");
    const statusEl = document.getElementById("cfg-resume-status");
    const enabled = Boolean(document.getElementById("cfg-send-resume")?.checked);
    const mode = document.getElementById("cfg-resume-mode")?.value || "attach";
    if (!sel) return;

    const currentVal = state.config.default_resume_id ? String(state.config.default_resume_id) : "";
    const opts = [`<option value="">Use default marked in Resumes &amp; Recruiters</option>`];
    for (const r of state.resumes || []) {
      const hasFile = Boolean(r.file_path);
      const hasLink = Boolean(r.external_url);
      const tag = hasFile && hasLink ? "file + link" : hasFile ? "file" : hasLink ? "link only" : "no file/link";
      const defLabel = r.is_default ? " ★" : "";
      opts.push(`<option value="${r.id}">${esc(r.name)}${defLabel} (${tag})</option>`);
    }
    sel.innerHTML = opts.join("");
    if (currentVal && [...sel.options].some((o) => o.value === currentVal)) {
      sel.value = currentVal;
    } else {
      sel.value = "";
    }

    sel.disabled = !enabled;
    const modeEl = document.getElementById("cfg-resume-mode");
    if (modeEl) modeEl.disabled = !enabled;

    if (!statusEl) return;
    if (!enabled) {
      statusEl.textContent = "Resume attachment is currently disabled.";
      return;
    }
    const chosenId = Number(sel.value) || null;
    const chosen =
      (chosenId ? (state.resumes || []).find((r) => r.id === chosenId) : null) ||
      (state.resumes || []).find((r) => r.is_default) ||
      null;
    if (!chosen) {
      statusEl.textContent = "No default resume found yet. Add one in Resumes & Recruiters.";
      return;
    }
    const parts = [];
    if (mode === "attach" || mode === "both") {
      parts.push(chosen.file_name ? `File ready: ${chosen.file_name}` : "No file uploaded — upload a PDF/DOCX first");
    }
    if (mode === "link" || mode === "both") {
      parts.push(chosen.external_url ? `Link ready: ${chosen.external_url}` : "No external link saved");
    }
    statusEl.textContent = `Active resume: ${chosen.name} — ${parts.join(" · ")}`;
  }

  async function loadResumesForSettings() {
    try {
      const res = await api("/api/resumes");
      state.resumes = res.resumes || [];
      populateDefaultResumeSelect();
    } catch (_) {
      // keep existing list
    }
  }

  function hydrateSettings() {
    const cfg = state.config || {};
    document.getElementById("cfg-mode").value = cfg.mode || "dry_run";
    document.getElementById("cfg-daily-limit").value = cfg.daily_limit ?? 15;
    document.getElementById("cfg-conn-daily-limit").value = cfg.connection_daily_limit ?? 15;
    document.getElementById("cfg-min-delay").value = cfg.min_delay_seconds ?? 35;
    document.getElementById("cfg-max-delay").value = cfg.max_delay_seconds ?? 85;
    document.getElementById("cfg-conn-min-delay").value = cfg.connection_min_delay_seconds ?? 10;
    document.getElementById("cfg-conn-max-delay").value = cfg.connection_max_delay_seconds ?? 22;
    const behavior = getSendBehavior(cfg);
    document.getElementById("cfg-behavior-review").checked = behavior === "review";
    document.getElementById("cfg-behavior-auto").checked = behavior === "auto";
    document.getElementById("cfg-behavior-draft").checked = behavior === "draft";
    document.getElementById("cfg-headless").checked = Boolean(cfg.headless);
    document.getElementById("chk-prefer-custom").checked = cfg.prefer_custom_message !== false;

    const sendResumeEl = document.getElementById("cfg-send-resume");
    const resumeModeEl = document.getElementById("cfg-resume-mode");
    if (sendResumeEl) sendResumeEl.checked = Boolean(cfg.send_resume_with_message);
    if (resumeModeEl) resumeModeEl.value = cfg.resume_attach_mode || "attach";
    populateDefaultResumeSelect();

    const sendNoteChk = document.getElementById("conn-send-note");
    const noteWrap = document.getElementById("conn-note-wrap");
    const noteTa = document.getElementById("conn-note-template");
    if (sendNoteChk && noteWrap && noteTa) {
      sendNoteChk.checked = Boolean(cfg.connection_send_note);
      noteWrap.classList.toggle("hidden", !sendNoteChk.checked);
      noteTa.value = cfg.connection_note_template || "";
      document.getElementById("conn-note-count").textContent = `${noteTa.value.length} / 300 characters`;
    }
    updateRunButtonLabel();
  }

  function hydrateTemplate() {
    const tpl = state.template || {};
    document.getElementById("tpl-name").value = tpl.name || "Default Referral Draft";
    document.getElementById("tpl-body").value = tpl.body || "";
    const catEl = document.getElementById("tpl-category");
    const subjEl = document.getElementById("tpl-subject");
    const notesEl = document.getElementById("tpl-notes");
    if (catEl) catEl.value = tpl.category || "referral";
    if (subjEl) subjEl.value = tpl.subject || "";
    if (notesEl) notesEl.value = tpl.notes || "";
  }

  function populatePreviewSelect() {
    const sel = document.getElementById("preview-contact-select");
    const prev = sel.value;
    if (!state.contacts.length) {
      sel.innerHTML = `<option value="">No contacts</option>`;
      return;
    }
    sel.innerHTML = state.contacts
      .slice(0, 200)
      .map((c) => `<option value="${c.id}">${esc(c.full_name || c.profile_url)} — ${esc(c.company || "No company")}</option>`)
      .join("");
    if (prev && [...sel.options].some((o) => o.value === prev)) {
      sel.value = prev;
    }
  }

  async function refreshLivePreview() {
    const sel = document.getElementById("preview-contact-select");
    const body = document.getElementById("tpl-body").value;
    const preferCustom = document.getElementById("chk-prefer-custom").checked;
    const metaEl = document.getElementById("preview-meta");
    const warnEl = document.getElementById("preview-warning");
    const boxEl = document.getElementById("preview-box");

    if (!sel.value) {
      metaEl.innerHTML = "";
      warnEl.classList.add("hidden");
      boxEl.textContent = body || "Import a contact to preview your personalized message.";
      return;
    }

    try {
      const res = await api("/api/template/preview", {
        method: "POST",
        body: JSON.stringify({
          contact_id: Number(sel.value),
          body,
          prefer_custom_message: preferCustom,
        }),
      });
      metaEl.innerHTML = `
        <span class="pill pill-info">Source: ${esc(res.source)}</span>
        <span class="pill ${res.valid ? "pill-green" : "pill-red"}">${res.valid ? "Ready to send" : "Needs attention"}</span>
        <span class="pill pill-muted">${res.message.length} chars</span>
      `;
      if (res.missing_keys && res.missing_keys.length) {
        warnEl.textContent = `Missing fields for ${res.contact_name || "this contact"}: ${res.missing_keys.join(", ")}. Add defaults like {field|fallback} or fill the column.`;
        warnEl.classList.remove("hidden");
      } else {
        warnEl.classList.add("hidden");
      }
      boxEl.textContent = res.message;
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function loadStateAndContacts() {
    const [st, cs, rs] = await Promise.all([
      api("/api/state"),
      api(
        `/api/contacts?status=${encodeURIComponent(state.filterStatus)}` +
          `&search=${encodeURIComponent(state.search)}` +
          `&page=${state.page}&page_size=${state.pageSize}`
      ),
      api("/api/resumes").catch(() => ({ resumes: [] })),
    ]);
    state.stats = st.stats;
    state.config = st.config;
    state.template = st.template;
    state.resumes = rs.resumes || [];
    state.playwrightAvailable = st.playwright_available;
    state.contacts = cs.contacts;
    state.totalContacts = cs.total ?? cs.contacts.length;
    state.page = cs.page ?? 1;
    state.totalPages = cs.total_pages ?? 1;

    renderStats();
    renderPlaywrightStatus();
    renderContacts();
    renderPagination();
    hydrateSettings();
    hydrateTemplate();
    updateRunBanner(st.run);
  }

  async function loadContactsOnly() {
    const [st, cs] = await Promise.all([
      api("/api/state"),
      api(
        `/api/contacts?status=${encodeURIComponent(state.filterStatus)}` +
          `&search=${encodeURIComponent(state.search)}` +
          `&page=${state.page}&page_size=${state.pageSize}`
      ),
    ]);
    state.stats = st.stats;
    state.contacts = cs.contacts;
    state.totalContacts = cs.total ?? cs.contacts.length;
    state.page = cs.page ?? 1;
    state.totalPages = cs.total_pages ?? 1;
    renderStats();
    renderContacts();
    renderPagination();
  }

  async function loadLogs() {
    const data = await api("/api/logs?limit=100");
    const tbody = document.getElementById("logs-tbody");
    if (!data.logs.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-state">No activity yet.</td></tr>`;
      return;
    }
    tbody.innerHTML = data.logs
      .map(
        (l) => `
          <tr>
            <td class="muted">${esc((l.created_at || "").replace("T", " ").slice(0, 19))}</td>
            <td><span class="pill pill-muted">${esc(l.mode)}</span></td>
            <td>${esc(l.full_name || "—")}</td>
            <td>${statusPill(l.status)}</td>
            <td>${esc(l.details || "")}</td>
          </tr>
        `
      )
      .join("");
  }

  function renderConnectionStats() {
    const a = state.connStats || {};
    const limit = a.daily_limit ?? (state.config.connection_daily_limit || 0);
    const total = a.total ?? 0;
    const totalInvited = a.total_invited ?? ((a.sent ?? 0) + (a.accepted ?? 0));
    const accepted = a.accepted ?? 0;
    const refSent = a.referral_sent ?? 0;
    const refQueued = a.referral_queued ?? 0;
    const readyRef = a.ready_for_referral ?? 0;
    const failedSkipped = a.failed_or_skipped ?? ((a.failed ?? 0) + (a.skipped ?? 0));
    const sentToday = a.sent_today ?? 0;

    document.getElementById("conn-stat-total").textContent = total;
    document.getElementById("conn-stat-pending").textContent = a.pending ?? 0;
    document.getElementById("conn-stat-sent").textContent = a.sent ?? 0;
    document.getElementById("conn-stat-accepted").textContent = accepted;
    document.getElementById("conn-stat-ref-sent").textContent = refSent;
    document.getElementById("conn-stat-failed").textContent = failedSkipped;

    document.getElementById("conn-quota-pill").textContent =
      `Today: ${sentToday} / ${limit > 0 ? limit : "∞"}`;
    const quotaInput = document.getElementById("conn-quota-input");
    if (quotaInput && document.activeElement !== quotaInput) {
      quotaInput.value = limit;
    }
    document.getElementById("conn-stat-connected").textContent = `Already Connected: ${a.already_connected ?? 0}`;
    document.getElementById("conn-stat-already-pending").textContent = `Already Pending: ${a.already_pending ?? 0}`;
    document.getElementById("conn-stat-ref-queued").textContent = `Referral Queued: ${refQueued}`;
    document.getElementById("conn-stat-ready-ref").textContent = `Ready for Referral: ${readyRef}`;

    // Funnel bars
    const invitedPct = total > 0 ? Math.min(100, (totalInvited / total) * 100) : 0;
    const acceptPct = a.acceptance_rate ?? 0;
    const refPct = a.referral_rate ?? 0;
    const quotaPct = a.quota_pct ?? (limit > 0 ? Math.min(100, (sentToday / limit) * 100) : 0);

    document.getElementById("funnel-invited-label").textContent = `${totalInvited} / ${total}`;
    document.getElementById("funnel-invited-bar").style.width = `${invitedPct.toFixed(1)}%`;
    document.getElementById("funnel-accepted-label").textContent = `${accepted} (${acceptPct}% accept rate)`;
    document.getElementById("funnel-accepted-bar").style.width = `${Math.min(100, acceptPct).toFixed(1)}%`;
    document.getElementById("funnel-referral-label").textContent = `${refSent} (${refPct}% of accepted)`;
    document.getElementById("funnel-referral-bar").style.width = `${Math.min(100, refPct).toFixed(1)}%`;
    document.getElementById("funnel-quota-label").textContent =
      limit > 0 ? `${sentToday} / ${limit} (${quotaPct}%)` : `${sentToday} sent today`;
    document.getElementById("funnel-quota-bar").style.width = `${Math.min(100, quotaPct).toFixed(1)}%`;

    // Highlight active KPI card
    document.querySelectorAll(".conn-stat-card").forEach((card) => {
      card.classList.toggle("active", card.dataset.connFilter === state.connFilterStatus);
    });

    // Update queue-accepted button label
    const btnQueueAll = document.getElementById("btn-queue-accepted");
    if (btnQueueAll) {
      btnQueueAll.textContent =
        readyRef > 0 ? `Queue Accepted for Referral (${readyRef})` : "Queue Accepted for Referral";
    }

    // Last 7 days bar chart
    const chartEl = document.getElementById("conn-daily-chart");
    if (chartEl) {
      const series = a.daily_series || [];
      const maxVal = Math.max(1, ...series.map((d) => d.invites_sent || 0));
      chartEl.innerHTML = series
        .map((d) => {
          const val = d.invites_sent || 0;
          const heightPct = val > 0 ? Math.max(6, (val / maxVal) * 100) : 0;
          const tip = `${d.label}: ${val} invite(s), ${d.accepted || 0} accepted, ${d.referrals_sent || 0} referral(s)`;
          return `
            <div class="bar-col" title="${esc(tip)}">
              <span class="bar-count">${val > 0 ? val : ""}</span>
              <div class="bar-track">
                <div class="bar-fill" style="height:${heightPct.toFixed(1)}%"></div>
              </div>
              <span class="bar-label">${esc(d.label)}</span>
            </div>
          `;
        })
        .join("");
    }
  }

  function referralBadge(req) {
    if (req.referral_status === "sent") {
      return `<span class="pill pill-green">referral sent</span>`;
    }
    if (req.referral_status === "queued") {
      return `<span class="pill pill-blue">queued in outreach</span>`;
    }
    if (req.status === "accepted") {
      return `<span class="pill pill-amber">ready for referral</span>`;
    }
    return `<span class="muted">—</span>`;
  }

  function renderConnectionRequests() {
    const tbody = document.getElementById("conn-tbody");
    if (!state.connRequests.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-state">No target profiles match this view. Click <strong>Auto-Scroll &amp; Scrape</strong> or <strong>+ Add Profile URL(s)</strong>.</td></tr>`;
    } else {
      tbody.innerHTML = state.connRequests
        .map((r) => {
          const titleLine = [r.position, r.company].filter(Boolean).join(" @ ") || "—";
          const errHtml = r.last_error ? `<div class="error-note">${esc(r.last_error)}</div>` : "";
          const noteLine = r.note ? `<div class="muted" title="${esc(r.note)}">Note: ${esc(r.note.slice(0, 48))}${r.note.length > 48 ? "…" : ""}</div>` : "";
          const dateLine = r.accepted_at
            ? `<div class="muted" style="margin-top:4px;">Accepted ${esc(r.accepted_at.slice(0, 10))}</div>`
            : r.sent_at
              ? `<div class="muted" style="margin-top:4px;">Invited ${esc(r.sent_at.slice(0, 10))}</div>`
              : "";
          const canMarkAccepted = r.status === "sent" || r.status === "already_pending";
          const canQueueRef =
            (r.status === "accepted" || r.status === "already_connected") && r.referral_status === "none";
          const flagPill = r.is_flagged
            ? `<span class="pill pill-flag" title="${esc(r.flag_reason || "Flagged")}">⚑ ${esc(r.flag_reason || "Flagged")}</span>`
            : "";
          const isFollowing = r.follow_status === "followed" || r.follow_status === "already_following";
          const followPill = isFollowing ? `<span class="pill pill-info">Following</span>` : "";

          return `
            <tr data-conn-id="${r.id}">
              <td>
                <div class="contact-name">${esc(r.full_name || "Profile URL")}</div>
                <a class="contact-link" href="${esc(r.profile_url)}" target="_blank" rel="noopener">${esc(r.profile_url)}</a>
                ${flagPill || followPill ? `<div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:4px;">${flagPill}${followPill}</div>` : ""}
              </td>
              <td>${esc(titleLine)}${noteLine}</td>
              <td>
                ${statusPill(r.status)}
                ${dateLine}
                ${errHtml}
              </td>
              <td>
                ${referralBadge(r)}
                ${r.referral_sent_at ? `<div class="muted" style="margin-top:4px;">${esc(r.referral_sent_at.slice(0, 10))}</div>` : ""}
              </td>
              <td class="col-actions">
                <div class="row-actions">
                  ${canMarkAccepted ? `<button class="btn btn-primary btn-sm" data-conn-act="accepted" data-id="${r.id}">Accepted</button>` : ""}
                  ${canQueueRef ? `<button class="btn btn-primary btn-sm" data-conn-act="queue_ref" data-id="${r.id}">Queue Referral</button>` : ""}
                  ${!isFollowing ? `<button class="btn btn-secondary btn-sm" data-conn-act="follow" data-id="${r.id}">Follow</button>` : ""}
                  <button class="btn btn-secondary btn-sm${r.is_flagged ? " btn-flagged" : ""}" data-conn-act="flag" data-id="${r.id}">${r.is_flagged ? "⚑ Flagged" : "Flag"}</button>
                  ${r.status === "pending" ? `<button class="btn btn-secondary btn-sm" data-conn-act="sent" data-id="${r.id}">Mark Sent</button>` : ""}
                  ${r.status === "pending" ? `<button class="btn btn-ghost btn-sm" data-conn-act="skip" data-id="${r.id}">Skip</button>` : ""}
                  <button class="btn btn-ghost btn-sm" data-conn-act="delete" data-id="${r.id}" title="Delete">×</button>
                </div>
              </td>
            </tr>
          `;
        })
        .join("");
    }

    const info = document.getElementById("conn-pagination-info");
    const pageEl = document.getElementById("conn-pagination-page");
    const prevBtn = document.getElementById("btn-conn-prev");
    const nextBtn = document.getElementById("btn-conn-next");
    if (state.connTotal === 0) {
      info.textContent = "Showing 0 profiles";
    } else {
      const start = (state.connPage - 1) * state.connPageSize + 1;
      const end = Math.min(state.connTotal, start + state.connRequests.length - 1);
      info.textContent = `Showing ${start.toLocaleString()}–${end.toLocaleString()} of ${state.connTotal.toLocaleString()} profiles`;
    }
    pageEl.textContent = `Page ${state.connPage} / ${state.connTotalPages}`;
    prevBtn.disabled = state.connPage <= 1;
    nextBtn.disabled = state.connPage >= state.connTotalPages;
  }

  async function loadConnectionRequests() {
    const res = await api(
      `/api/connections?status=${encodeURIComponent(state.connFilterStatus)}` +
        `&search=${encodeURIComponent(state.connSearch)}` +
        `&page=${state.connPage}&page_size=${state.connPageSize}`
    );
    state.connRequests = res.requests || [];
    state.connStats = res.analytics || res.stats || {};
    state.connTotal = res.total ?? state.connRequests.length;
    state.connPage = res.page ?? 1;
    state.connTotalPages = res.total_pages ?? 1;
    renderConnectionStats();
    renderConnectionRequests();
  }

  function updateRunBanner(run) {
    const banner = document.getElementById("run-banner");
    const title = document.getElementById("run-banner-title");
    const detail = document.getElementById("run-banner-detail");
    const spinner = document.getElementById("run-spinner");
    const stopBtn = document.getElementById("btn-stop-run");

    if (run && run.running) {
      state.wasRunning = true;
      banner.classList.remove("hidden");
      spinner.classList.remove("hidden");
      stopBtn.classList.remove("hidden");
      title.textContent = `Running (${run.mode}): ${run.processed} / ${run.total || "?"}`;
      const last = (run.events || []).slice(-1)[0];
      detail.textContent = last ? (last.details || last.message || (last.seconds ? `Waiting ${last.seconds}s…` : "")) : "";

      if (run.pending_confirmation) {
        const pc = run.pending_confirmation;
        document.getElementById("confirm-target").textContent = `${pc.full_name} (${pc.position || ""} @ ${pc.company || ""})`;
        document.getElementById("confirm-body").textContent = pc.message;
        const cr = document.getElementById("confirm-resume");
        if (cr) {
          if (pc.resume_label) {
            cr.textContent = `Resume: ${pc.resume_label}`;
            cr.classList.remove("hidden");
          } else {
            cr.classList.add("hidden");
          }
        }
        openModal("modal-confirm");
      } else {
        closeModal("modal-confirm");
      }
      schedulePoll();
    } else {
      closeModal("modal-confirm");
      if (state.wasRunning) {
        state.wasRunning = false;
        loadContactsOnly();
        loadConnectionRequests();
        if (run && run.summary) {
          const s = run.summary;
          if (run.mode === "connect") {
            toast(
              `Connections finished: sent=${s.sent}, already_connected=${s.already_connected}, already_pending=${s.already_pending}, skipped=${s.skipped}, failed=${s.failed}` +
                (s.stopped_reason ? ` — ${s.stopped_reason}` : ""),
              s.failed > 0 ? "info" : "success"
            );
          } else if (run.mode === "discover") {
            toast(
              `Scraped ${s.discovered ?? 0} profile(s): ${s.inserted ?? 0} new, ${s.already_connected_local ?? 0} already connected, ${s.already_queued ?? 0} already tracked` +
                (s.sent ? `, sent=${s.sent}` : "") +
                (s.stopped_reason ? ` — ${s.stopped_reason}` : ""),
              s.failed > 0 ? "info" : "success"
            );
          } else {
            toast(
              `Finished (${s.mode}): sent=${s.sent}, drafted=${s.drafted}, previewed=${s.previewed}, skipped=${s.skipped}, failed=${s.failed}` +
                (s.stopped_reason ? ` — ${s.stopped_reason}` : ""),
              s.failed > 0 ? "info" : "success"
            );
          }
        }
      }
      if (run && run.last_error) {
        banner.classList.remove("hidden");
        spinner.classList.add("hidden");
        stopBtn.classList.add("hidden");
        title.textContent = "Last run stopped with error";
        detail.textContent = run.last_error;
      } else {
        banner.classList.add("hidden");
      }
      if (state.pollTimer) {
        clearTimeout(state.pollTimer);
        state.pollTimer = null;
      }
    }
  }

  function schedulePoll() {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(async () => {
      try {
        const run = await api("/api/run/status");
        updateRunBanner(run);
        if (run.running) {
          if (run.mode === "connect" || run.mode === "discover") await loadConnectionRequests();
          else await loadContactsOnly();
        }
      } catch (_) {
        // ignore transient poll error
      }
    }, 1200);
  }

  async function startBatch(mode) {
    try {
      const status = await api("/api/run/start", {
        method: "POST",
        body: JSON.stringify({ mode }),
      });
      updateRunBanner(status);
      toast(`Started ${mode} run.`, "success");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function wireEvents() {
    // Tabs
    document.querySelectorAll(".tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // Stat filter cards (Outreach Queue only)
    document.querySelectorAll(".stat-card[data-filter]").forEach((card) => {
      card.addEventListener("click", () => {
        state.filterStatus = card.dataset.filter;
        state.page = 1;
        document.getElementById("status-filter").value = state.filterStatus;
        switchTab("queue");
        loadContactsOnly();
      });
    });

    // Search & filter
    let searchTimer = null;
    document.getElementById("search-input").addEventListener("input", (e) => {
      state.search = e.target.value;
      state.page = 1;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(loadContactsOnly, 220);
    });
    document.getElementById("status-filter").addEventListener("change", (e) => {
      state.filterStatus = e.target.value;
      state.page = 1;
      loadContactsOnly();
    });

    // Pagination
    document.getElementById("btn-page-prev").addEventListener("click", () => {
      if (state.page > 1) {
        state.page -= 1;
        loadContactsOnly();
      }
    });
    document.getElementById("btn-page-next").addEventListener("click", () => {
      if (state.page < state.totalPages) {
        state.page += 1;
        loadContactsOnly();
      }
    });

    // Import file
    document.getElementById("file-import").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      try {
        const buf = await file.arrayBuffer();
        const bytes = new Uint8Array(buf);
        let binary = "";
        for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i]);
        const b64 = btoa(binary);
        const res = await api("/api/import", {
          method: "POST",
          body: JSON.stringify({ filename: file.name, content_b64: b64 }),
        });
        const s = res.summary;
        toast(`Imported ${s.inserted} new, updated ${s.updated}, skipped ${s.skipped_sent} sent / ${s.skipped_invalid} invalid.`, "success");
        await loadContactsOnly();
      } catch (err) {
        toast(err.message, "error");
      } finally {
        e.target.value = "";
      }
    });

    // Load sample
    document.getElementById("btn-load-sample").addEventListener("click", async () => {
      try {
        const res = await api("/api/import-sample", { method: "POST", body: "{}" });
        toast(`Loaded sample contacts: ${res.summary.inserted} new, ${res.summary.updated} updated.`, "success");
        await loadContactsOnly();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Contact row actions
    document.getElementById("contacts-tbody").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-act]");
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const act = btn.dataset.act;
      const contact = state.contacts.find((c) => c.id === id);
      if (!contact) return;

      try {
        if (act === "open") {
          const res = await api(`/api/contacts/${id}/open`, { method: "POST", body: "{}" });
          const resumeNote = res.resume_name && res.resume_file_url ? ` • Attach resume: ${res.resume_name}` : "";
          toast(
            (res.copied ? `Copied & opened ${contact.full_name}'s profile!` : `Opened profile (${res.clipboard_backend}).`) + resumeNote,
            "success"
          );
        } else if (act === "preview") {
          state.activeModalContact = contact;
          const res = await api(`/api/contacts/${id}/preview`, { method: "POST", body: "{}" });
          document.getElementById("modal-preview-title").textContent = `Message for ${contact.full_name || "Contact"}`;
          const resumeSub = res.resume_name ? ` • Resume: ${res.resume_name} (${res.resume_attach_mode})` : "";
          document.getElementById("modal-preview-sub").textContent =
            `${contact.position || ""} @ ${contact.company || ""} • Source: ${res.source}${resumeSub}`;
          document.getElementById("modal-preview-body").textContent = res.message;
          const warn = document.getElementById("modal-preview-warning");
          if (res.missing_keys && res.missing_keys.length) {
            warn.textContent = `Missing placeholders: ${res.missing_keys.join(", ")}`;
            warn.classList.remove("hidden");
          } else {
            warn.classList.add("hidden");
          }
          openModal("modal-preview");
        } else if (act === "flag") {
          window.openFlagModal({
            profileUrl: contact.profile_url,
            fullName: contact.full_name,
            isFlagged: Boolean(contact.is_flagged),
            flagReason: contact.flag_reason || "",
          });
        } else if (act === "follow") {
          await window.followLinkedInProfile({
            profileUrl: contact.profile_url,
            fullName: contact.full_name,
            btn,
          });
        } else if (act === "sent") {
          await api(`/api/contacts/${id}`, {
            method: "PATCH",
            body: JSON.stringify({ status: "sent", rendered_message: contact.preview_message || "" }),
          });
          toast(`Marked ${contact.full_name} as sent.`, "success");
          await loadContactsOnly();
        } else if (act === "skip") {
          await api(`/api/contacts/${id}`, {
            method: "PATCH",
            body: JSON.stringify({ status: "skipped" }),
          });
          await loadContactsOnly();
        } else if (act === "delete") {
          await api(`/api/contacts/${id}`, { method: "DELETE" });
          await loadContactsOnly();
        }
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Modal preview actions
    document.getElementById("btn-modal-copy").addEventListener("click", async () => {
      if (!state.activeModalContact) return;
      try {
        await api(`/api/contacts/${state.activeModalContact.id}/copy`, { method: "POST", body: "{}" });
        toast("Copied personalized message to clipboard.", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    });
    document.getElementById("btn-modal-open").addEventListener("click", async () => {
      if (!state.activeModalContact) return;
      try {
        await api(`/api/contacts/${state.activeModalContact.id}/open`, { method: "POST", body: "{}" });
        toast("Copied & opened LinkedIn profile!", "success");
        closeModal("modal-preview");
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Modal close buttons
    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.close));
    });

    // Add contact modal
    document.getElementById("btn-add-contact").addEventListener("click", () => openModal("modal-add"));
    document.getElementById("form-add-contact").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/contacts", {
          method: "POST",
          body: JSON.stringify({
            profile_url: document.getElementById("add-url").value,
            first_name: document.getElementById("add-first").value,
            last_name: document.getElementById("add-last").value,
            company: document.getElementById("add-company").value,
            position: document.getElementById("add-position").value,
            target_role: document.getElementById("add-role").value,
            job_link: document.getElementById("add-job-link").value,
            custom_note: document.getElementById("add-note").value,
            custom_message: document.getElementById("add-custom-msg").value,
          }),
        });
        e.target.reset();
        closeModal("modal-add");
        toast("Connection saved.", "success");
        await loadContactsOnly();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Reset failed
    document.getElementById("btn-reset-failed").addEventListener("click", async () => {
      const res = await api("/api/contacts/reset", { method: "POST", body: JSON.stringify({ from_status: "failed" }) });
      toast(`Reset ${res.reset} failed contact(s) to pending.`, "info");
      await loadContactsOnly();
    });

    // Batch actions
    document.getElementById("btn-dry-run").addEventListener("click", () => startBatch("dry_run"));
    document.getElementById("btn-start-playwright").addEventListener("click", () => startBatch("playwright"));
    document.getElementById("btn-stop-run").addEventListener("click", async () => {
      await api("/api/run/stop", { method: "POST", body: "{}" });
      toast("Stopping batch…");
    });

    // Playwright confirm modal
    document.querySelectorAll("[data-confirm]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api("/api/run/confirm", {
            method: "POST",
            body: JSON.stringify({ decision: btn.dataset.confirm }),
          });
          closeModal("modal-confirm");
        } catch (err) {
          toast(err.message, "error");
        }
      });
    });

    // Draft template editor
    document.querySelectorAll(".chip[data-insert]").forEach((chip) => {
      chip.addEventListener("click", () => {
        const ta = document.getElementById("tpl-body");
        const start = ta.selectionStart ?? ta.value.length;
        const end = ta.selectionEnd ?? start;
        const token = chip.dataset.insert;
        ta.value = ta.value.slice(0, start) + token + ta.value.slice(end);
        ta.focus();
        ta.selectionStart = ta.selectionEnd = start + token.length;
        refreshLivePreview();
      });
    });

    let previewTimer = null;
    document.getElementById("tpl-body").addEventListener("input", () => {
      clearTimeout(previewTimer);
      previewTimer = setTimeout(refreshLivePreview, 220);
    });
    document.getElementById("preview-contact-select").addEventListener("change", refreshLivePreview);
    document.getElementById("chk-prefer-custom").addEventListener("change", refreshLivePreview);

    document.getElementById("btn-save-template").addEventListener("click", async () => {
      try {
        const name = document.getElementById("tpl-name").value;
        const body = document.getElementById("tpl-body").value;
        const category = document.getElementById("tpl-category")?.value || "referral";
        const subject = document.getElementById("tpl-subject")?.value || "";
        const notes = document.getElementById("tpl-notes")?.value || "";
        const preferCustom = document.getElementById("chk-prefer-custom").checked;
        await api("/api/template", { method: "PUT", body: JSON.stringify({ name, body, category, subject, notes, make_active: true }) });
        await api("/api/config", { method: "PUT", body: JSON.stringify({ prefer_custom_message: preferCustom }) });
        state.template = { name, body, category, subject, notes };
        state.config.prefer_custom_message = preferCustom;
        document.dispatchEvent(new CustomEvent("app:templates-updated"));
        toast("Draft saved & queue previews updated.", "success");
        await loadContactsOnly();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    document.getElementById("cfg-send-resume")?.addEventListener("change", populateDefaultResumeSelect);
    document.getElementById("cfg-default-resume")?.addEventListener("change", () => {
      const val = document.getElementById("cfg-default-resume").value;
      state.config.default_resume_id = val ? Number(val) : null;
      populateDefaultResumeSelect();
    });
    document.getElementById("cfg-resume-mode")?.addEventListener("change", populateDefaultResumeSelect);
    document.getElementById("btn-cfg-manage-resumes")?.addEventListener("click", () => {
      const tabBtn = document.querySelector('.tab[data-tab="library"]');
      if (tabBtn) tabBtn.click();
    });
    document.addEventListener("app:resumes-updated", () => {
      loadResumesForSettings();
    });

    // Settings
    document.getElementById("btn-save-config").addEventListener("click", async () => {
      try {
        const selected = document.querySelector('input[name="pw-send-behavior"]:checked')?.value || "review";
        const defaultResumeVal = document.getElementById("cfg-default-resume")?.value || "";
        const payload = {
          mode: document.getElementById("cfg-mode").value,
          daily_limit: Number(document.getElementById("cfg-daily-limit").value),
          connection_daily_limit: Number(document.getElementById("cfg-conn-daily-limit").value),
          min_delay_seconds: Number(document.getElementById("cfg-min-delay").value),
          max_delay_seconds: Number(document.getElementById("cfg-max-delay").value),
          connection_min_delay_seconds: Number(document.getElementById("cfg-conn-min-delay").value),
          connection_max_delay_seconds: Number(document.getElementById("cfg-conn-max-delay").value),
          confirm_before_send: selected === "review",
          draft_only: selected === "draft",
          headless: document.getElementById("cfg-headless").checked,
          send_resume_with_message: Boolean(document.getElementById("cfg-send-resume")?.checked),
          default_resume_id: defaultResumeVal ? Number(defaultResumeVal) : null,
          resume_attach_mode: document.getElementById("cfg-resume-mode")?.value || "attach",
        };
        const res = await api("/api/config", { method: "PUT", body: JSON.stringify(payload) });
        state.config = res.config;
        renderStats();
        renderConnectionStats();
        updateRunButtonLabel();
        populateDefaultResumeSelect();
        const labelMap = {
          review: "Review and then send",
          auto: "Full automation (no review)",
          draft: "Draft only",
        };
        const resumeNote = payload.send_resume_with_message ? ` • Resume: ${payload.resume_attach_mode}` : "";
        toast(`Settings saved (${labelMap[selected]}${resumeNote}).`, "success");
      } catch (err) {
        toast(err.message, "error");
      }
    });

    document.getElementById("btn-refresh-logs").addEventListener("click", loadLogs);

    // Connection Requests tab
    let connSearchTimer = null;
    document.getElementById("conn-search-input").addEventListener("input", (e) => {
      state.connSearch = e.target.value;
      state.connPage = 1;
      clearTimeout(connSearchTimer);
      connSearchTimer = setTimeout(loadConnectionRequests, 220);
    });
    document.getElementById("conn-status-filter").addEventListener("change", (e) => {
      state.connFilterStatus = e.target.value;
      state.connPage = 1;
      loadConnectionRequests();
    });
    document.getElementById("btn-conn-prev").addEventListener("click", () => {
      if (state.connPage > 1) {
        state.connPage -= 1;
        loadConnectionRequests();
      }
    });
    document.getElementById("btn-conn-next").addEventListener("click", () => {
      if (state.connPage < state.connTotalPages) {
        state.connPage += 1;
        loadConnectionRequests();
      }
    });

    document.getElementById("conn-send-note").addEventListener("change", (e) => {
      document.getElementById("conn-note-wrap").classList.toggle("hidden", !e.target.checked);
    });
    document.getElementById("conn-note-template").addEventListener("input", (e) => {
      document.getElementById("conn-note-count").textContent = `${e.target.value.length} / 300 characters`;
    });
    document.getElementById("btn-save-conn-note").addEventListener("click", async () => {
      try {
        const res = await api("/api/config", {
          method: "PUT",
          body: JSON.stringify({
            connection_send_note: document.getElementById("conn-send-note").checked,
            connection_note_template: document.getElementById("conn-note-template").value.slice(0, 300),
          }),
        });
        state.config = res.config;
        toast("Connection note settings saved.", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    });

    document.getElementById("btn-discover-conn").addEventListener("click", () => openModal("modal-discover"));
    document.querySelectorAll("[data-discover-url]").forEach((chip) => {
      chip.addEventListener("click", () => {
        document.getElementById("disc-url").value = chip.dataset.discoverUrl;
      });
    });
    document.getElementById("form-discover").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const status = await api("/api/connections/discover", {
          method: "POST",
          body: JSON.stringify({
            source_url: document.getElementById("disc-url").value,
            max_profiles: Number(document.getElementById("disc-max-profiles").value),
            max_scrolls: Number(document.getElementById("disc-max-scrolls").value),
            send_after_scrape: document.getElementById("disc-send-after").checked,
          }),
        });
        closeModal("modal-discover");
        updateRunBanner(status);
        toast("Started auto-scrolling LinkedIn for new profiles…", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    });

    document.getElementById("btn-add-conn").addEventListener("click", () => openModal("modal-add-conn"));
    document.getElementById("form-add-conn").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/connections", {
          method: "POST",
          body: JSON.stringify({
            urls_text: document.getElementById("conn-bulk-urls").value,
            note: document.getElementById("conn-bulk-note").value,
          }),
        });
        const s = res.summary;
        e.target.reset();
        closeModal("modal-add-conn");
        toast(
          `Added ${s.inserted} profile(s), updated ${s.updated}, skipped ${s.skipped_sent} existing / ${s.skipped_invalid} invalid.`,
          "success"
        );
        await loadConnectionRequests();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    document.getElementById("file-conn-import").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      try {
        const buf = await file.arrayBuffer();
        const bytes = new Uint8Array(buf);
        let binary = "";
        for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i]);
        const res = await api("/api/connections/import", {
          method: "POST",
          body: JSON.stringify({ filename: file.name, content_b64: btoa(binary) }),
        });
        const s = res.summary;
        toast(
          `Imported ${s.inserted} target(s), updated ${s.updated}, skipped ${s.skipped_sent} existing / ${s.skipped_invalid} invalid.`,
          "success"
        );
        await loadConnectionRequests();
      } catch (err) {
        toast(err.message, "error");
      } finally {
        e.target.value = "";
      }
    });

    document.getElementById("btn-conn-reset-failed").addEventListener("click", async () => {
      const res = await api("/api/connections/reset", {
        method: "POST",
        body: JSON.stringify({ from_status: "failed" }),
      });
      toast(`Reset ${res.reset} failed request(s) to pending.`, "info");
      await loadConnectionRequests();
    });

    document.getElementById("btn-conn-reset-skipped").addEventListener("click", async () => {
      const res = await api("/api/connections/reset", {
        method: "POST",
        body: JSON.stringify({ from_status: "skipped" }),
      });
      toast(`Reset ${res.reset} skipped request(s) to pending.`, "info");
      await loadConnectionRequests();
    });

    document.getElementById("btn-start-connect").addEventListener("click", async () => {
      try {
        const status = await api("/api/connections/run/start", { method: "POST", body: "{}" });
        updateRunBanner(status);
        toast("Started sending connection requests.", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    });

    document.querySelectorAll(".conn-stat-card").forEach((card) => {
      card.addEventListener("click", () => {
        state.connFilterStatus = card.dataset.connFilter;
        state.connPage = 1;
        document.getElementById("conn-status-filter").value = state.connFilterStatus;
        loadConnectionRequests();
      });
    });

    document.getElementById("form-conn-quota").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const newLimit = Math.max(0, Math.min(200, Number(document.getElementById("conn-quota-input").value) || 0));
        const res = await api("/api/config", {
          method: "PUT",
          body: JSON.stringify({ connection_daily_limit: newLimit }),
        });
        state.config = res.config;
        document.getElementById("cfg-conn-daily-limit").value = newLimit;
        toast(
          newLimit > 0
            ? `Daily invite limit updated to ${newLimit}/day.`
            : "Daily invite limit set to unlimited.",
          "success"
        );
        await loadConnectionRequests();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    document.getElementById("btn-sync-accepted").addEventListener("click", async () => {
      try {
        const res = await api("/api/connections/sync", { method: "POST", body: "{}" });
        const s = res.synced || {};
        toast(`Synced: ${s.accepted_detected ?? 0} newly accepted, ${s.referrals_synced ?? 0} referral(s) sent.`, "success");
        await loadConnectionRequests();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    document.getElementById("btn-queue-accepted").addEventListener("click", async () => {
      try {
        const res = await api("/api/connections/queue-accepted", { method: "POST", body: "{}" });
        toast(
          res.queued > 0
            ? `Queued ${res.queued} accepted connection(s) in Outreach Queue for referral messages!`
            : "No accepted connections waiting to be queued.",
          res.queued > 0 ? "success" : "info"
        );
        await loadConnectionRequests();
        await loadContactsOnly();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    document.getElementById("conn-tbody").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-conn-act]");
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const act = btn.dataset.connAct;
      const req = state.connRequests.find((r) => r.id === id);
      try {
        if (act === "flag" && req) {
          window.openFlagModal({
            profileUrl: req.profile_url,
            fullName: req.full_name,
            isFlagged: Boolean(req.is_flagged),
            flagReason: req.flag_reason || "",
          });
          return;
        }
        if (act === "follow" && req) {
          await window.followLinkedInProfile({
            profileUrl: req.profile_url,
            fullName: req.full_name,
            btn,
          });
          return;
        }
        if (act === "queue_ref") {
          await api(`/api/connections/${id}/queue-referral`, { method: "POST", body: "{}" });
          toast("Queued in Outreach Queue for job referral message!", "success");
          await loadContactsOnly();
        } else if (act === "accepted") {
          await api(`/api/connections/${id}`, {
            method: "PATCH",
            body: JSON.stringify({ status: "accepted" }),
          });
          toast("Marked accepted! Ready to queue for referral.", "success");
        } else if (act === "sent" || act === "skip") {
          await api(`/api/connections/${id}`, {
            method: "PATCH",
            body: JSON.stringify({ status: act === "sent" ? "sent" : "skipped" }),
          });
        } else if (act === "delete") {
          await api(`/api/connections/${id}`, { method: "DELETE" });
        }
        await loadConnectionRequests();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    document.addEventListener("app:data-synced", () => {
      loadContactsOnly().catch(() => {});
      loadConnectionRequests().catch(() => {});
    });
  }

  wireEvents();
  loadStateAndContacts().catch((err) => toast(`Failed to load dashboard: ${err.message}`, "error"));
})();
