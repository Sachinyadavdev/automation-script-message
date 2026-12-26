(() => {
  "use strict";

  const lib = {
    tplCategory: "all",
    templates: [],
    resumes: [],
    recruiters: [],
    recStatus: "all",
    recSearch: "",
    editingResumeId: null,
    editingTplId: null,
    editingRecId: null,
    sendingRec: null,
  };

  function esc(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function showToast(msg, kind = "info") {
    const c = document.getElementById("toast-container");
    if (!c) return;
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    c.appendChild(el);
    setTimeout(() => el.remove(), 3800);
  }

  async function api(url, options = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
    return data;
  }

  function openModal(id) {
    document.getElementById(id)?.classList.remove("hidden");
  }
  function closeModal(id) {
    document.getElementById(id)?.classList.add("hidden");
  }

  function safeHref(raw) {
    const s = String(raw || "").trim();
    if (!s) return "";
    if (s.startsWith("/api/") || /^https?:\/\//i.test(s)) return s;
    return "";
  }

  function rateColor(rate, sent) {
    if (!sent) return "fill-blue";
    if (rate >= 25) return "fill-green";
    if (rate >= 10) return "fill-amber";
    return "fill-blue";
  }

  function renderRateBar(sent, success, rate) {
    const pct = sent > 0 ? Math.min(100, Number(rate) || 0) : 0;
    const cls = rateColor(pct, sent);
    return `
      <div class="lib-rate-box">
        <div class="lib-rate-meta">
          <span>${sent} sent · ${success} success</span>
          <strong>${sent > 0 ? `${pct.toFixed(1)}%` : "—"}</strong>
        </div>
        <div class="progress-track"><div class="progress-fill ${cls}" style="width:${pct.toFixed(1)}%"></div></div>
      </div>
    `;
  }

  // ------------------------------------------------------------------
  // Saved Draft Templates
  // ------------------------------------------------------------------
  function renderTemplates() {
    const box = document.getElementById("saved-templates-list");
    if (!box) return;
    if (!lib.templates.length) {
      box.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">No saved templates in this category yet. Write a draft below and click <strong>Save to Library</strong>.</div>`;
      return;
    }

    const catMap = {
      recruiter: "pill-blue",
      referral: "pill-green",
      follow_up: "pill-amber",
      cold_email: "pill-info",
      other: "pill-muted",
    };

    box.innerHTML = lib.templates
      .map((t) => {
        const catLabel = String(t.category || "referral").replaceAll("_", " ");
        const activePill = t.is_active ? `<span class="pill pill-green">Active Queue</span>` : "";
        return `
          <div class="lib-card ${t.is_active ? "lib-card-active" : ""}">
            <div class="lib-card-head">
              <div>
                <h4 class="lib-card-title">${esc(t.name)}</h4>
                <div class="lib-card-meta">
                  <span class="pill ${catMap[t.category] || "pill-muted"}">${esc(catLabel)}</span>
                  ${activePill}
                </div>
              </div>
              <button type="button" class="btn btn-ghost btn-sm" data-tpl-act="delete" data-id="${t.id}" title="Delete template">×</button>
            </div>
            ${t.subject ? `<div class="muted" style="font-size:12px;"><strong>Subject:</strong> ${esc(t.subject)}</div>` : ""}
            <p class="lib-snippet">${esc(t.body || "")}</p>
            ${t.notes ? `<div class="muted" style="font-size:11.5px;">${esc(t.notes)}</div>` : ""}
            ${renderRateBar(t.sent_count || 0, t.success_count || 0, t.success_rate || 0)}
            <div class="lib-card-actions">
              <button type="button" class="btn btn-secondary btn-sm" data-tpl-act="sent" data-id="${t.id}">+1 Sent</button>
              <button type="button" class="btn btn-secondary btn-sm" data-tpl-act="success" data-id="${t.id}">+1 Success</button>
              <button type="button" class="btn btn-secondary btn-sm" data-tpl-act="load" data-id="${t.id}">Load</button>
              <button type="button" class="btn btn-secondary btn-sm" data-tpl-act="copy" data-id="${t.id}">Copy</button>
              ${!t.is_active ? `<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="activate" data-id="${t.id}">Use for Queue</button>` : ""}
              <button type="button" class="btn btn-ghost btn-sm" data-tpl-act="stats" data-id="${t.id}">Stats</button>
            </div>
          </div>
        `;
      })
      .join("");
  }

  async function loadTemplates() {
    const res = await api(`/api/templates?category=${encodeURIComponent(lib.tplCategory)}`);
    lib.templates = res.templates || [];
    renderTemplates();
  }

  function loadTemplateIntoEditor(tpl) {
    document.getElementById("tpl-name").value = tpl.name || "";
    document.getElementById("tpl-category").value = tpl.category || "referral";
    document.getElementById("tpl-subject").value = tpl.subject || "";
    document.getElementById("tpl-body").value = tpl.body || "";
    document.getElementById("tpl-notes").value = tpl.notes || "";
    document.getElementById("tpl-body").dispatchEvent(new Event("input"));
    showToast(`Loaded "${tpl.name}" into editor.`, "info");
  }

  // ------------------------------------------------------------------
  // Resume Variants
  // ------------------------------------------------------------------
  function renderResumes() {
    const grid = document.getElementById("resumes-grid");
    if (!grid) return;
    if (!lib.resumes.length) {
      grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">No resume types saved yet. Click <strong>+ Add Resume Type</strong> to add your first version.</div>`;
      return;
    }

    grid.innerHTML = lib.resumes
      .map((r) => {
        const fileUrl = r.file_path ? `/api/resumes/${r.id}/file` : "";
        const extUrl = safeHref(r.external_url);
        const linkBtns = [];
        if (fileUrl) {
          linkBtns.push(`<a class="btn btn-secondary btn-sm" href="${esc(fileUrl)}" target="_blank" rel="noopener">Open File ↗</a>`);
        }
        if (extUrl) {
          linkBtns.push(`<a class="btn btn-secondary btn-sm" href="${esc(extUrl)}" target="_blank" rel="noopener">Open Link ↗</a>`);
        }
        return `
          <div class="lib-card ${r.is_default ? "lib-card-active" : ""}">
            <div class="lib-card-head">
              <div>
                <h4 class="lib-card-title">${esc(r.name)}</h4>
                <div class="lib-card-meta">
                  <span class="pill pill-blue">${esc(r.role_type || "General")}</span>
                  ${r.version ? `<span class="pill pill-muted">${esc(r.version)}</span>` : ""}
                  ${r.is_default ? `<span class="pill pill-green">Default</span>` : ""}
                </div>
              </div>
              <button type="button" class="btn btn-ghost btn-sm" data-res-act="delete" data-id="${r.id}" title="Delete resume">×</button>
            </div>
            ${r.file_name ? `<div class="muted" style="font-size:12px;">File: ${esc(r.file_name)}</div>` : ""}
            ${r.notes ? `<p class="lib-snippet">${esc(r.notes)}</p>` : ""}
            ${renderRateBar(r.sent_count || 0, r.success_count || 0, r.success_rate || 0)}
            <div class="lib-card-actions">
              <button type="button" class="btn btn-secondary btn-sm" data-res-act="sent" data-id="${r.id}">+1 Sent</button>
              <button type="button" class="btn btn-secondary btn-sm" data-res-act="success" data-id="${r.id}">+1 Success</button>
              ${linkBtns.join("")}
              ${!r.is_default ? `<button type="button" class="btn btn-ghost btn-sm" data-res-act="default" data-id="${r.id}">Set Default</button>` : ""}
              <button type="button" class="btn btn-ghost btn-sm" data-res-act="edit" data-id="${r.id}">Edit</button>
            </div>
          </div>
        `;
      })
      .join("");
  }

  async function loadResumes() {
    const res = await api("/api/resumes");
    lib.resumes = res.resumes || [];
    renderResumes();
  }

  function openResumeModal(resume = null) {
    lib.editingResumeId = resume ? resume.id : null;
    document.getElementById("modal-resume-title").textContent = resume ? "Edit Resume Type" : "Add Resume Type";
    document.getElementById("res-name").value = resume?.name || "";
    document.getElementById("res-role-type").value = resume?.role_type || "";
    document.getElementById("res-version").value = resume?.version || "";
    document.getElementById("res-url").value = resume?.external_url || "";
    document.getElementById("res-sent").value = resume?.sent_count ?? 0;
    document.getElementById("res-success").value = resume?.success_count ?? 0;
    document.getElementById("res-notes").value = resume?.notes || "";
    document.getElementById("res-default").checked = Boolean(resume?.is_default);
    document.getElementById("res-file").value = "";
    document.getElementById("res-file-current").textContent = resume?.file_name
      ? `Current file: ${resume.file_name} (choose a file only to replace it)`
      : "";
    openModal("modal-resume");
  }

  // ------------------------------------------------------------------
  // HR & Recruiters Directory
  // ------------------------------------------------------------------
  function recStatusPill(status) {
    const map = {
      new: "pill-blue",
      contacted: "pill-amber",
      follow_up: "pill-info",
      replied: "pill-green",
      interviewing: "pill-blue",
      offer: "pill-green",
      closed: "pill-muted",
    };
    return `<span class="pill ${map[status] || "pill-muted"}">${esc(String(status || "new").replaceAll("_", " "))}</span>`;
  }

  function renderRecruiterStats(stats = {}) {
    document.getElementById("rec-stat-total").textContent = stats.total ?? 0;
    document.getElementById("rec-stat-new").textContent = stats.new ?? 0;
    document.getElementById("rec-stat-contacted").textContent = stats.contacted ?? 0;
    document.getElementById("rec-stat-replied").textContent = stats.replied ?? 0;
    document.getElementById("rec-stat-interviewing").textContent = stats.interviewing ?? 0;
    document.getElementById("rec-stat-offer").textContent = stats.offer ?? 0;
    document.querySelectorAll(".rec-stat-card").forEach((c) => {
      c.classList.toggle("active", c.dataset.recFilter === lib.recStatus);
    });
  }

  function renderRecruiters() {
    const tbody = document.getElementById("rec-tbody");
    if (!tbody) return;
    if (!lib.recruiters.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-state">No HR or recruiter contacts match this view. Click <strong>+ Add HR / Recruiter</strong> to save one.</td></tr>`;
      return;
    }

    tbody.innerHTML = lib.recruiters
      .map((r) => {
        const li = safeHref(r.linkedin_url);
        const contactParts = [];
        if (r.email) contactParts.push(`<div><strong>Email:</strong> ${esc(r.email)}</div>`);
        if (r.phone) contactParts.push(`<div><strong>Phone:</strong> ${esc(r.phone)}</div>`);
        if (r.location) contactParts.push(`<div class="muted">${esc(r.location)}</div>`);
        const metaParts = [];
        if (r.template_name) metaParts.push(`<div><strong>Draft:</strong> ${esc(r.template_name)}</div>`);
        if (r.resume_name) metaParts.push(`<div><strong>Resume:</strong> ${esc(r.resume_name)}</div>`);
        const canMarkSuccess = !r.success_counted && r.status !== "closed";
        return `
          <tr>
            <td>
              <div class="contact-name">${esc(r.full_name)}</div>
              ${li ? `<a class="contact-link" href="${esc(li)}" target="_blank" rel="noopener">LinkedIn ↗</a>` : ""}
              ${r.notes ? `<div class="muted" style="font-size:11.5px;margin-top:2px;">${esc(r.notes)}</div>` : ""}
            </td>
            <td>
              <div>${esc(r.company || "—")}</div>
              <div class="muted">${esc(r.role_title || "")}</div>
            </td>
            <td style="font-size:12.5px;">${contactParts.join("") || `<span class="muted">—</span>`}</td>
            <td style="font-size:12.5px;">${metaParts.join("") || `<span class="muted">Not sent yet</span>`}</td>
            <td>
              ${recStatusPill(r.status)}
              ${r.last_contacted_at ? `<div class="muted" style="margin-top:4px;font-size:11.5px;">${esc(r.last_contacted_at.slice(0, 10))}</div>` : ""}
            </td>
            <td class="col-actions">
              <div class="row-actions">
                <button type="button" class="btn btn-primary btn-sm" data-rec-act="send" data-id="${r.id}">Send Draft</button>
                ${canMarkSuccess ? `<button type="button" class="btn btn-secondary btn-sm" data-rec-act="success" data-id="${r.id}" title="Mark replied and update template/resume success rate">Mark Success</button>` : ""}
                <button type="button" class="btn btn-secondary btn-sm" data-rec-act="edit" data-id="${r.id}">Edit</button>
                <button type="button" class="btn btn-ghost btn-sm" data-rec-act="delete" data-id="${r.id}" title="Delete">×</button>
              </div>
            </td>
          </tr>
        `;
      })
      .join("");
  }

  async function loadRecruiters() {
    const res = await api(
      `/api/recruiters?status=${encodeURIComponent(lib.recStatus)}&search=${encodeURIComponent(lib.recSearch)}`
    );
    lib.recruiters = res.recruiters || [];
    renderRecruiterStats(res.stats || {});
    renderRecruiters();
  }

  function openRecruiterModal(rec = null) {
    lib.editingRecId = rec ? rec.id : null;
    document.getElementById("modal-recruiter-title").textContent = rec ? "Edit HR / Recruiter" : "Add HR / Recruiter";
    document.getElementById("rec-name").value = rec?.full_name || "";
    document.getElementById("rec-role-title").value = rec?.role_title || "";
    document.getElementById("rec-company").value = rec?.company || "";
    document.getElementById("rec-location").value = rec?.location || "";
    document.getElementById("rec-email").value = rec?.email || "";
    document.getElementById("rec-phone").value = rec?.phone || "";
    document.getElementById("rec-linkedin").value = rec?.linkedin_url || "";
    document.getElementById("rec-status").value = rec?.status || "new";
    document.getElementById("rec-notes").value = rec?.notes || "";
    openModal("modal-recruiter");
  }

  // ------------------------------------------------------------------
  // Quick Send Draft to Recruiter (connects Templates + Resumes + HR)
  // ------------------------------------------------------------------
  function interpolate(text, ctx) {
    return String(text || "").replace(/\{\{?([a-zA-Z0-9_]+)(?:\|([^}]*))?\}\}?/g, (_, key, fallback) => {
      const val = ctx[key];
      if (val !== undefined && val !== null && String(val).trim() !== "") return String(val);
      return fallback !== undefined ? fallback : "";
    });
  }

  function updateQuickSendPreview() {
    const rec = lib.sendingRec;
    if (!rec) return;
    const tplId = Number(document.getElementById("rec-send-template").value) || null;
    const resId = Number(document.getElementById("rec-send-resume").value) || null;
    const tpl = lib.templates.find((t) => t.id === tplId) || null;
    const resume = lib.resumes.find((r) => r.id === resId) || null;

    const first = (rec.full_name || "").split(/\s+/)[0] || "";
    const last = (rec.full_name || "").split(/\s+/).slice(1).join(" ");
    const resumeLink = resume
      ? (resume.external_url || (resume.file_path ? `${location.origin}/api/resumes/${resume.id}/file` : ""))
      : "";
    const vars = {
      greeting_name: first,
      first_name: first,
      last_name: last,
      full_name: rec.full_name || "",
      company: rec.company || "",
      position: rec.role_title || "",
      target_role: rec.role_title || "",
      email: rec.email || "",
      phone: rec.phone || "",
      location: rec.location || "",
      resume_name: resume?.name || "",
      resume_link: resumeLink,
    };

    const subject = tpl?.subject ? interpolate(tpl.subject, vars) : "";
    const body = tpl ? interpolate(tpl.body, vars) : "";
    const subjWrap = document.getElementById("rec-send-subject-wrap");
    subjWrap.classList.toggle("hidden", !subject);
    document.getElementById("rec-send-subject").value = subject;
    document.getElementById("rec-send-body").value = body;

    const infoEl = document.getElementById("rec-send-resume-info");
    if (resume) {
      const fLink = resume.file_path ? `/api/resumes/${resume.id}/file` : safeHref(resume.external_url);
      infoEl.innerHTML = fLink
        ? `Selected resume: <strong>${esc(resume.name)}</strong> — <a class="contact-link" href="${esc(fLink)}" target="_blank" rel="noopener">Open file / link to attach ↗</a>`
        : `Selected resume: <strong>${esc(resume.name)}</strong>`;
    } else {
      infoEl.textContent = "No resume attached (optional).";
    }

    const mailBtn = document.getElementById("rec-send-mailto");
    if (rec.email) {
      mailBtn.classList.remove("hidden");
      mailBtn.href = `mailto:${encodeURIComponent(rec.email)}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;
    } else {
      mailBtn.classList.add("hidden");
    }

    const liBtn = document.getElementById("rec-send-linkedin");
    const liUrl = safeHref(rec.linkedin_url);
    if (liUrl) {
      liBtn.classList.remove("hidden");
      liBtn.href = liUrl;
    } else {
      liBtn.classList.add("hidden");
    }
  }

  async function openQuickSendModal(rec) {
    // Always fetch latest all-category templates and resumes before sending
    const [tplRes, resRes] = await Promise.all([api("/api/templates?category=all"), api("/api/resumes")]);
    lib.templates = tplRes.templates || [];
    lib.resumes = resRes.resumes || [];
    lib.sendingRec = rec;

    document.getElementById("rec-send-title").textContent = `Send Draft to ${rec.full_name}`;
    document.getElementById("rec-send-sub").textContent = [rec.role_title, rec.company].filter(Boolean).join(" @ ") || "HR / Recruiter";

    const tplSel = document.getElementById("rec-send-template");
    if (!lib.templates.length) {
      tplSel.innerHTML = `<option value="">No saved templates</option>`;
    } else {
      tplSel.innerHTML = lib.templates
        .map((t) => `<option value="${t.id}">${esc(t.name)} (${esc(t.category)} · ${t.sent_count > 0 ? t.success_rate + "%" : "new"})</option>`)
        .join("");
      const preferred =
        lib.templates.find((t) => t.id === rec.template_id) ||
        lib.templates.find((t) => t.category === "recruiter") ||
        lib.templates.find((t) => t.is_active) ||
        lib.templates[0];
      if (preferred) tplSel.value = String(preferred.id);
    }

    const resSel = document.getElementById("rec-send-resume");
    resSel.innerHTML =
      `<option value="">— None —</option>` +
      lib.resumes
        .map((r) => `<option value="${r.id}">${esc(r.name)}${r.version ? ` (${esc(r.version)})` : ""} · ${r.sent_count > 0 ? r.success_rate + "%" : "new"}</option>`)
        .join("");
    const defRes =
      lib.resumes.find((r) => r.id === rec.resume_id) ||
      lib.resumes.find((r) => r.is_default) ||
      null;
    if (defRes) resSel.value = String(defRes.id);

    updateQuickSendPreview();
    openModal("modal-recruiter-send");
  }

  function fileToBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const result = String(reader.result || "");
        const idx = result.indexOf(",");
        resolve(idx >= 0 ? result.slice(idx + 1) : result);
      };
      reader.onerror = () => reject(new Error("Could not read selected file."));
      reader.readAsDataURL(file);
    });
  }

  async function refreshAllLibrary() {
    await Promise.all([loadTemplates(), loadResumes(), loadRecruiters()]);
  }

  function wire() {
    // Load when switching to Message Draft or Resumes & Recruiters tabs
    document.querySelectorAll('.tab[data-tab="draft"]').forEach((b) => {
      b.addEventListener("click", () => loadTemplates().catch((e) => showToast(e.message, "error")));
    });
    document.querySelectorAll('.tab[data-tab="library"]').forEach((b) => {
      b.addEventListener("click", () =>
        Promise.all([loadResumes(), loadRecruiters()]).catch((e) => showToast(e.message, "error"))
      );
    });

    document.querySelectorAll("[data-lib-close]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.libClose));
    });

    document.addEventListener("app:templates-updated", () => {
      loadTemplates().catch(() => {});
    });

    // Template controls
    document.getElementById("tpl-category-filter")?.addEventListener("change", (e) => {
      lib.tplCategory = e.target.value;
      loadTemplates().catch((err) => showToast(err.message, "error"));
    });

    document.getElementById("btn-tpl-new")?.addEventListener("click", () => {
      document.getElementById("tpl-name").value = "";
      document.getElementById("tpl-category").value = "recruiter";
      document.getElementById("tpl-subject").value = "";
      document.getElementById("tpl-body").value = "";
      document.getElementById("tpl-notes").value = "";
      document.getElementById("tpl-name").focus();
      showToast("Ready to create a new draft template.", "info");
    });

    document.getElementById("btn-save-template-draft")?.addEventListener("click", async () => {
      const name = document.getElementById("tpl-name").value.trim();
      const body = document.getElementById("tpl-body").value;
      if (!name) {
        showToast("Enter a Draft Name first.", "error");
        document.getElementById("tpl-name").focus();
        return;
      }
      if (!body.trim()) {
        showToast("Enter message text before saving.", "error");
        return;
      }
      try {
        await api("/api/templates", {
          method: "POST",
          body: JSON.stringify({
            name,
            body,
            category: document.getElementById("tpl-category").value,
            subject: document.getElementById("tpl-subject").value,
            notes: document.getElementById("tpl-notes").value,
            make_active: false,
          }),
        });
        showToast(`Saved "${name}" to template library.`, "success");
        await loadTemplates();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("saved-templates-list")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-tpl-act]");
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const act = btn.dataset.tplAct;
      const tpl = lib.templates.find((t) => t.id === id);
      if (!tpl) return;
      try {
        if (act === "load") {
          loadTemplateIntoEditor(tpl);
        } else if (act === "copy") {
          const res = await api(`/api/templates/${id}/copy`, { method: "POST", body: "{}" });
          if (!res.copied && navigator.clipboard?.writeText) {
            await navigator.clipboard.writeText(tpl.body || "").catch(() => {});
          }
          showToast(`Copied "${tpl.name}" to clipboard.`, "success");
        } else if (act === "sent" || act === "success" || act === "activate") {
          await api(`/api/templates/${id}/mark`, { method: "POST", body: JSON.stringify({ outcome: act }) });
          await loadTemplates();
          if (act === "activate") {
            loadTemplateIntoEditor(tpl);
            document.dispatchEvent(new CustomEvent("app:data-synced"));
          } else {
            showToast(act === "success" ? "Recorded template success!" : "Recorded template sent.", "success");
          }
        } else if (act === "stats") {
          lib.editingTplId = id;
          document.getElementById("tpl-stats-target").textContent = tpl.name;
          document.getElementById("tstat-name").value = tpl.name;
          document.getElementById("tstat-category").value = tpl.category || "referral";
          document.getElementById("tstat-sent").value = tpl.sent_count ?? 0;
          document.getElementById("tstat-success").value = tpl.success_count ?? 0;
          document.getElementById("tstat-notes").value = tpl.notes || "";
          openModal("modal-tpl-stats");
        } else if (act === "delete") {
          if (!confirm(`Delete template "${tpl.name}"?`)) return;
          await api(`/api/templates/${id}`, { method: "DELETE" });
          await loadTemplates();
          showToast("Template deleted.", "info");
        }
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("form-tpl-stats")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!lib.editingTplId) return;
      try {
        await api(`/api/templates/${lib.editingTplId}`, {
          method: "PATCH",
          body: JSON.stringify({
            name: document.getElementById("tstat-name").value,
            category: document.getElementById("tstat-category").value,
            sent_count: Number(document.getElementById("tstat-sent").value) || 0,
            success_count: Number(document.getElementById("tstat-success").value) || 0,
            notes: document.getElementById("tstat-notes").value,
          }),
        });
        closeModal("modal-tpl-stats");
        await loadTemplates();
        showToast("Template stats updated.", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Resume controls
    document.getElementById("btn-add-resume")?.addEventListener("click", () => openResumeModal(null));
    document.getElementById("form-resume")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const fileInput = document.getElementById("res-file");
      const file = fileInput.files?.[0];
      try {
        const payload = {
          name: document.getElementById("res-name").value.trim(),
          role_type: document.getElementById("res-role-type").value.trim() || "General",
          version: document.getElementById("res-version").value.trim(),
          external_url: document.getElementById("res-url").value.trim(),
          sent_count: Number(document.getElementById("res-sent").value) || 0,
          success_count: Number(document.getElementById("res-success").value) || 0,
          notes: document.getElementById("res-notes").value.trim(),
          is_default: document.getElementById("res-default").checked,
        };
        if (file) {
          payload.file_name = file.name;
          payload.content_b64 = await fileToBase64(file);
        }
        if (lib.editingResumeId) {
          await api(`/api/resumes/${lib.editingResumeId}`, { method: "PATCH", body: JSON.stringify(payload) });
          showToast("Resume updated.", "success");
        } else {
          await api("/api/resumes", { method: "POST", body: JSON.stringify(payload) });
          showToast("Resume type saved.", "success");
        }
        closeModal("modal-resume");
        await loadResumes();
        document.dispatchEvent(new CustomEvent("app:resumes-updated"));
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("resumes-grid")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-res-act]");
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const act = btn.dataset.resAct;
      const resume = lib.resumes.find((r) => r.id === id);
      if (!resume) return;
      try {
        if (act === "edit") {
          openResumeModal(resume);
        } else if (act === "sent" || act === "success" || act === "default") {
          const outcome = act === "default" ? "set_default" : act;
          await api(`/api/resumes/${id}/mark`, { method: "POST", body: JSON.stringify({ outcome }) });
          await loadResumes();
          document.dispatchEvent(new CustomEvent("app:resumes-updated"));
          showToast(
            act === "success"
              ? "Recorded resume success!"
              : act === "sent"
                ? "Recorded resume sent."
                : `"${resume.name}" set as default.`,
            "success"
          );
        } else if (act === "delete") {
          if (!confirm(`Delete resume "${resume.name}"?`)) return;
          await api(`/api/resumes/${id}`, { method: "DELETE" });
          await loadResumes();
          document.dispatchEvent(new CustomEvent("app:resumes-updated"));
          showToast("Resume deleted.", "info");
        }
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // HR & Recruiters controls
    document.getElementById("btn-add-recruiter")?.addEventListener("click", () => openRecruiterModal(null));
    document.querySelectorAll(".rec-stat-card").forEach((card) => {
      card.addEventListener("click", () => {
        lib.recStatus = card.dataset.recFilter;
        document.getElementById("rec-status-filter").value = lib.recStatus;
        loadRecruiters().catch((err) => showToast(err.message, "error"));
      });
    });

    let recSearchTimer = null;
    document.getElementById("rec-search")?.addEventListener("input", (e) => {
      lib.recSearch = e.target.value;
      clearTimeout(recSearchTimer);
      recSearchTimer = setTimeout(() => loadRecruiters().catch(() => {}), 220);
    });
    document.getElementById("rec-status-filter")?.addEventListener("change", (e) => {
      lib.recStatus = e.target.value;
      loadRecruiters().catch((err) => showToast(err.message, "error"));
    });

    document.getElementById("form-recruiter")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const payload = {
          full_name: document.getElementById("rec-name").value.trim(),
          role_title: document.getElementById("rec-role-title").value.trim(),
          company: document.getElementById("rec-company").value.trim(),
          location: document.getElementById("rec-location").value.trim(),
          email: document.getElementById("rec-email").value.trim(),
          phone: document.getElementById("rec-phone").value.trim(),
          linkedin_url: document.getElementById("rec-linkedin").value.trim(),
          status: document.getElementById("rec-status").value,
          notes: document.getElementById("rec-notes").value.trim(),
        };
        if (lib.editingRecId) {
          await api(`/api/recruiters/${lib.editingRecId}`, { method: "PATCH", body: JSON.stringify(payload) });
          showToast("Recruiter contact updated.", "success");
        } else {
          await api("/api/recruiters", { method: "POST", body: JSON.stringify(payload) });
          showToast("Recruiter contact saved.", "success");
        }
        closeModal("modal-recruiter");
        await loadRecruiters();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("rec-tbody")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-rec-act]");
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const act = btn.dataset.recAct;
      const rec = lib.recruiters.find((r) => r.id === id);
      if (!rec) return;
      try {
        if (act === "send") {
          await openQuickSendModal(rec);
        } else if (act === "success") {
          await api(`/api/recruiters/${id}/mark-success`, {
            method: "POST",
            body: JSON.stringify({ status: "replied" }),
          });
          showToast(`Marked ${rec.full_name} replied & updated success rates!`, "success");
          await refreshAllLibrary();
        } else if (act === "edit") {
          openRecruiterModal(rec);
        } else if (act === "delete") {
          if (!confirm(`Delete ${rec.full_name}?`)) return;
          await api(`/api/recruiters/${id}`, { method: "DELETE" });
          await loadRecruiters();
          showToast("Recruiter removed.", "info");
        }
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Quick Send Modal events
    document.getElementById("rec-send-template")?.addEventListener("change", updateQuickSendPreview);
    document.getElementById("rec-send-resume")?.addEventListener("change", updateQuickSendPreview);
    document.getElementById("rec-send-body")?.addEventListener("input", () => {
      const rec = lib.sendingRec;
      if (!rec || !rec.email) return;
      const subj = document.getElementById("rec-send-subject").value;
      const body = document.getElementById("rec-send-body").value;
      document.getElementById("rec-send-mailto").href =
        `mailto:${encodeURIComponent(rec.email)}?subject=${encodeURIComponent(subj)}&body=${encodeURIComponent(body)}`;
    });

    document.getElementById("btn-rec-send-copy")?.addEventListener("click", async () => {
      const rec = lib.sendingRec;
      if (!rec) return;
      const tplId = Number(document.getElementById("rec-send-template").value) || null;
      const resId = Number(document.getElementById("rec-send-resume").value) || null;
      const rendered = document.getElementById("rec-send-body").value;
      try {
        const res = await api(`/api/recruiters/${rec.id}/send`, {
          method: "POST",
          body: JSON.stringify({
            template_id: tplId,
            resume_id: resId,
            rendered_message: rendered,
            copy: true,
            channel: "clipboard",
          }),
        });
        if (!res.copied && navigator.clipboard?.writeText) {
          await navigator.clipboard.writeText(rendered).catch(() => {});
        }
        closeModal("modal-recruiter-send");
        showToast(`Copied draft for ${rec.full_name} & updated sent counts!`, "success");
        await refreshAllLibrary();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    loadTemplates().catch(() => {});
  }

  wire();
})();
