(() => {
  "use strict";

  const ea = {
    status: "all",
    search: "",
    page: 1,
    pageSize: 50,
    total: 0,
    totalPages: 1,
    jobs: [],
    resumes: [],
    settings: {},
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

  function jobStatusPill(status) {
    const map = {
      discovered: "pill-blue",
      applied: "pill-green",
      needs_input: "pill-amber",
      skipped: "pill-muted",
      failed: "pill-red",
    };
    return `<span class="pill ${map[status] || "pill-muted"}">${esc(String(status || "").replaceAll("_", " "))}</span>`;
  }

  function renderStats(stats) {
    if (!stats) return;
    document.getElementById("ea-stat-total").textContent = stats.total ?? 0;
    document.getElementById("ea-stat-discovered").textContent = stats.discovered ?? 0;
    document.getElementById("ea-stat-applied").textContent = stats.applied ?? 0;
    document.getElementById("ea-stat-needs-input").textContent = stats.needs_input ?? 0;
    document.getElementById("ea-stat-skipped").textContent = stats.skipped ?? 0;
    document.getElementById("ea-stat-failed").textContent = stats.failed ?? 0;
    const limit = stats.daily_limit ?? 0;
    document.getElementById("ea-quota-pill").textContent =
      `Today: ${stats.applied_today ?? 0} / ${limit > 0 ? limit : "∞"}`;
    document.querySelectorAll(".ea-stat-card").forEach((c) => {
      c.classList.toggle("active", c.dataset.eaFilter === ea.status);
    });
  }

  function populateResumes() {
    const sel = document.getElementById("ea-resume");
    if (!sel) return;
    const current = ea.settings.default_resume_id ? String(ea.settings.default_resume_id) : "";
    const opts = [`<option value="">Use app default resume</option>`];
    for (const r of ea.resumes || []) {
      const tag = r.file_name ? r.file_name : r.external_url ? "link only" : "no file";
      opts.push(`<option value="${r.id}">${esc(r.name)}${r.is_default ? " ★" : ""} (${esc(tag)})</option>`);
    }
    sel.innerHTML = opts.join("");
    if (current && [...sel.options].some((o) => o.value === current)) {
      sel.value = current;
    } else {
      sel.value = "";
    }
  }

  function hydrateSettings(s) {
    if (!s) return;
    ea.settings = s;
    document.getElementById("ea-keywords").value = s.keywords || "";
    document.getElementById("ea-location").value = s.location || "";
    document.getElementById("ea-date-posted").value = s.date_posted || "week";
    document.getElementById("ea-custom-url").value = s.custom_search_url || "";
    document.getElementById("ea-max-run").value = s.max_apply_per_run ?? 10;
    document.getElementById("ea-daily-limit").value = s.daily_limit ?? 15;
    document.getElementById("ea-min-delay").value = s.min_delay_seconds ?? 15;
    document.getElementById("ea-max-delay").value = s.max_delay_seconds ?? 35;
    document.getElementById("ea-remote-only").checked = Boolean(s.remote_only);
    document.getElementById("ea-auto-submit").checked = Boolean(s.auto_submit);
    document.getElementById("ea-phone").value = s.phone || "";
    document.getElementById("ea-email").value = s.email || "";
    document.getElementById("ea-city").value = s.city || "";
    document.getElementById("ea-years").value = s.years_experience || "";
    document.getElementById("ea-current-ctc").value = s.current_ctc || "";
    document.getElementById("ea-expected-ctc").value = s.expected_ctc || "";
    document.getElementById("ea-notice").value = s.notice_period || "";
    document.getElementById("ea-work-auth").value = s.work_authorized || "Yes";
    document.getElementById("ea-sponsorship").value = s.needs_sponsorship || "No";
    document.getElementById("ea-blacklist").value = s.blacklist_companies || "";
    document.getElementById("ea-exclude-titles").value = s.exclude_title_keywords || "";
    document.getElementById("ea-required-words").value = s.required_keywords || "";

    const rules = Array.isArray(s.custom_answers) ? s.custom_answers : [];
    document.getElementById("ea-custom-answers").value = rules.map((r) => `${r.match} = ${r.answer}`).join("\n");
    populateResumes();

    const applyBtn = document.getElementById("btn-ea-start-apply");
    if (applyBtn) {
      applyBtn.textContent = s.auto_submit ? "Start Easy Apply (Auto)" : "Start Easy Apply (Review)";
    }
  }

  function renderJobs() {
    const tbody = document.getElementById("ea-tbody");
    if (!tbody) return;
    if (!ea.jobs.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-state">No jobs match this view. Click <strong>Scrape Easy Apply Jobs</strong> or <strong>+ Add Job URL(s)</strong>.</td></tr>`;
    } else {
      tbody.innerHTML = ea.jobs
        .map((j) => {
          const locLine = [j.location, j.workplace_type].filter(Boolean).join(" • ") || "—";
          const postedLine = j.posted_text ? `<div class="muted" style="font-size:11.5px;">${esc(j.posted_text)}</div>` : "";
          const errLine = j.last_error ? `<div class="error-note">${esc(j.last_error)}</div>` : "";
          const appliedLine = j.applied_at ? `<div class="muted" style="margin-top:4px;font-size:11.5px;">Applied ${esc(j.applied_at.slice(0, 10))}</div>` : "";
          const canApply = j.status !== "applied";

          return `
            <tr>
              <td>
                <div class="contact-name">${esc(j.title || `Job #${j.job_id}`)}</div>
                <a class="contact-link" href="${esc(j.job_url)}" target="_blank" rel="noopener">Open on LinkedIn ↗</a>
              </td>
              <td>
                <div>${esc(j.company || "—")}</div>
                <div class="muted">${esc(locLine)}</div>
                ${postedLine}
              </td>
              <td>
                ${jobStatusPill(j.status)}
                ${appliedLine}
                ${errLine}
              </td>
              <td class="muted" style="font-size:12.5px;">${esc(j.resume_name || "—")}</td>
              <td class="col-actions">
                <div class="row-actions">
                  ${canApply ? `<button type="button" class="btn btn-primary btn-sm" data-ea-act="apply" data-id="${j.id}">Apply</button>` : ""}
                  ${canApply ? `<button type="button" class="btn btn-secondary btn-sm" data-ea-act="applied" data-id="${j.id}">Applied</button>` : ""}
                  ${j.status === "discovered" ? `<button type="button" class="btn btn-ghost btn-sm" data-ea-act="skip" data-id="${j.id}">Skip</button>` : ""}
                  <button type="button" class="btn btn-ghost btn-sm" data-ea-act="delete" data-id="${j.id}" title="Delete">×</button>
                </div>
              </td>
            </tr>
          `;
        })
        .join("");
    }

    const info = document.getElementById("ea-page-info");
    const lbl = document.getElementById("ea-page-label");
    if (ea.total === 0) {
      info.textContent = "Showing 0 jobs";
    } else {
      const start = (ea.page - 1) * ea.pageSize + 1;
      const end = Math.min(ea.total, start + ea.jobs.length - 1);
      info.textContent = `Showing ${start.toLocaleString()}–${end.toLocaleString()} of ${ea.total.toLocaleString()} jobs`;
    }
    lbl.textContent = `Page ${ea.page} / ${ea.totalPages}`;
    document.getElementById("btn-ea-prev").disabled = ea.page <= 1;
    document.getElementById("btn-ea-next").disabled = ea.page >= ea.totalPages;
  }

  function updateBanner(run) {
    const banner = document.getElementById("ea-job-banner");
    const title = document.getElementById("ea-job-title");
    const detail = document.getElementById("ea-job-detail");
    const spinner = document.getElementById("ea-spinner");
    const stopBtn = document.getElementById("btn-ea-stop");
    const confirmModal = document.getElementById("modal-ea-confirm");

    if (run && run.running) {
      ea.wasRunning = true;
      banner.classList.remove("hidden");
      spinner.classList.remove("hidden");
      stopBtn.classList.remove("hidden");
      title.textContent = `${run.action === "discover" ? "Scraping Jobs" : "Easy Apply"} (${run.progress}/${run.total || "?"})`;
      detail.textContent = run.message || "";

      if (run.pending_confirmation) {
        const pc = run.pending_confirmation;
        document.getElementById("ea-confirm-target").textContent = `${pc.title} @ ${pc.company || "Company"} (${pc.location || ""})`;
        const lines = Object.entries(pc.answers || {}).map(([k, v]) => `${k}: ${v}`);
        document.getElementById("ea-confirm-answers").textContent = lines.length
          ? lines.join("\n")
          : "No extra fields modified (using LinkedIn defaults).";
        confirmModal.classList.remove("hidden");
      } else {
        confirmModal.classList.add("hidden");
      }
      schedulePoll();
    } else {
      confirmModal.classList.add("hidden");
      if (ea.wasRunning) {
        ea.wasRunning = false;
        loadJobs();
        if (run && run.last_error) showToast(run.last_error, "error");
        else if (run && run.message) showToast(run.message, "success");
      }
      if (run && run.last_error) {
        banner.classList.remove("hidden");
        spinner.classList.add("hidden");
        stopBtn.classList.add("hidden");
        title.textContent = "Easy Apply stopped with error";
        detail.textContent = run.last_error;
      } else {
        banner.classList.add("hidden");
      }
      if (ea.pollTimer) {
        clearTimeout(ea.pollTimer);
        ea.pollTimer = null;
      }
    }
  }

  function schedulePoll() {
    if (ea.pollTimer) clearTimeout(ea.pollTimer);
    ea.pollTimer = setTimeout(async () => {
      try {
        const st = await api("/api/jobs/state");
        renderStats(st.stats);
        updateBanner(st.job_run);
        if (st.job_run && st.job_run.running) await loadJobs();
      } catch (_) {
        // ignore transient poll error
      }
    }, 1400);
  }

  async function loadJobs() {
    const res = await api(
      `/api/jobs?status=${encodeURIComponent(ea.status)}&search=${encodeURIComponent(ea.search)}&page=${ea.page}&page_size=${ea.pageSize}`
    );
    ea.jobs = res.jobs || [];
    ea.total = res.total ?? 0;
    ea.page = res.page ?? 1;
    ea.totalPages = res.total_pages ?? 1;
    renderStats(res.stats);
    renderJobs();
  }

  async function loadAll() {
    const [st] = await Promise.all([api("/api/jobs/state"), loadJobs()]);
    ea.resumes = st.resumes || [];
    renderStats(st.stats);
    hydrateSettings(st.settings);
    updateBanner(st.job_run);
  }

  function readSettingsForm() {
    const resumeVal = document.getElementById("ea-resume").value;
    return {
      keywords: document.getElementById("ea-keywords").value.trim(),
      location: document.getElementById("ea-location").value.trim(),
      date_posted: document.getElementById("ea-date-posted").value,
      custom_search_url: document.getElementById("ea-custom-url").value.trim(),
      default_resume_id: resumeVal ? Number(resumeVal) : null,
      max_apply_per_run: Number(document.getElementById("ea-max-run").value) || 10,
      daily_limit: Number(document.getElementById("ea-daily-limit").value) || 0,
      min_delay_seconds: Number(document.getElementById("ea-min-delay").value) || 0,
      max_delay_seconds: Number(document.getElementById("ea-max-delay").value) || 0,
      remote_only: document.getElementById("ea-remote-only").checked,
      auto_submit: document.getElementById("ea-auto-submit").checked,
      phone: document.getElementById("ea-phone").value.trim(),
      email: document.getElementById("ea-email").value.trim(),
      city: document.getElementById("ea-city").value.trim(),
      years_experience: document.getElementById("ea-years").value.trim(),
      current_ctc: document.getElementById("ea-current-ctc").value.trim(),
      expected_ctc: document.getElementById("ea-expected-ctc").value.trim(),
      notice_period: document.getElementById("ea-notice").value.trim(),
      work_authorized: document.getElementById("ea-work-auth").value,
      needs_sponsorship: document.getElementById("ea-sponsorship").value,
      blacklist_companies: document.getElementById("ea-blacklist").value.trim(),
      exclude_title_keywords: document.getElementById("ea-exclude-titles").value.trim(),
      required_keywords: document.getElementById("ea-required-words").value.trim(),
      custom_answers: document.getElementById("ea-custom-answers").value,
    };
  }

  function wire() {
    document.querySelectorAll('.tab[data-tab="jobs"]').forEach((b) => {
      b.addEventListener("click", () => loadAll().catch((e) => showToast(e.message, "error")));
    });

    document.addEventListener("app:resumes-updated", async () => {
      try {
        const res = await api("/api/resumes");
        ea.resumes = res.resumes || [];
        populateResumes();
      } catch (_) {}
    });

    document.getElementById("btn-ea-save-settings")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/jobs/settings", {
          method: "PUT",
          body: JSON.stringify(readSettingsForm()),
        });
        hydrateSettings(res.settings);
        renderStats(res.stats);
        showToast("Easy Apply settings saved.", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("btn-ea-discover")?.addEventListener("click", async () => {
      try {
        // Persist latest search settings first so scraper uses exact values typed
        await api("/api/jobs/settings", { method: "PUT", body: JSON.stringify(readSettingsForm()) });
        const run = await api("/api/jobs/discover", {
          method: "POST",
          body: JSON.stringify({
            source_url: document.getElementById("ea-custom-url").value.trim(),
            max_jobs: Math.max(15, Number(document.getElementById("ea-max-run").value) || 25),
            max_scrolls: 10,
          }),
        });
        updateBanner(run);
        showToast("Started scraping LinkedIn Easy Apply jobs…", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("btn-ea-start-apply")?.addEventListener("click", async () => {
      try {
        await api("/api/jobs/settings", { method: "PUT", body: JSON.stringify(readSettingsForm()) });
        const run = await api("/api/jobs/apply", { method: "POST", body: "{}" });
        updateBanner(run);
        showToast("Started Easy Apply batch.", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("btn-ea-stop")?.addEventListener("click", async () => {
      await api("/api/jobs/stop", { method: "POST", body: "{}" });
      showToast("Stopping Easy Apply…");
    });

    document.getElementById("btn-ea-reset")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/jobs/reset", {
          method: "POST",
          body: JSON.stringify({ from_status: "all_retryable" }),
        });
        showToast(`Reset ${res.reset} job(s) back to ready.`, "info");
        await loadJobs();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("btn-ea-add")?.addEventListener("click", () => {
      document.getElementById("modal-ea-add").classList.remove("hidden");
    });
    ["btn-ea-add-close", "btn-ea-add-cancel"].forEach((id) => {
      document.getElementById(id)?.addEventListener("click", () => {
        document.getElementById("modal-ea-add").classList.add("hidden");
      });
    });

    document.getElementById("form-ea-add")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/jobs/add", {
          method: "POST",
          body: JSON.stringify({
            urls_text: document.getElementById("ea-add-urls").value,
            title: document.getElementById("ea-add-title").value.trim(),
            company: document.getElementById("ea-add-company").value.trim(),
          }),
        });
        const s = res.summary || {};
        e.target.reset();
        document.getElementById("modal-ea-add").classList.add("hidden");
        showToast(`Added ${s.inserted} job(s), updated ${s.updated}, skipped ${s.skipped_applied} applied / ${s.skipped_invalid} invalid.`, "success");
        await loadJobs();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.querySelectorAll("[data-ea-confirm]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api("/api/jobs/confirm", {
            method: "POST",
            body: JSON.stringify({ decision: btn.dataset.eaConfirm }),
          });
          document.getElementById("modal-ea-confirm").classList.add("hidden");
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    });

    document.querySelectorAll(".ea-stat-card").forEach((card) => {
      card.addEventListener("click", () => {
        ea.status = card.dataset.eaFilter;
        ea.page = 1;
        document.getElementById("ea-status-filter").value = ea.status;
        loadJobs().catch(() => {});
      });
    });

    let searchTimer = null;
    document.getElementById("ea-search")?.addEventListener("input", (e) => {
      ea.search = e.target.value;
      ea.page = 1;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => loadJobs().catch(() => {}), 220);
    });
    document.getElementById("ea-status-filter")?.addEventListener("change", (e) => {
      ea.status = e.target.value;
      ea.page = 1;
      loadJobs().catch(() => {});
    });
    document.getElementById("btn-ea-prev")?.addEventListener("click", () => {
      if (ea.page > 1) {
        ea.page -= 1;
        loadJobs();
      }
    });
    document.getElementById("btn-ea-next")?.addEventListener("click", () => {
      if (ea.page < ea.totalPages) {
        ea.page += 1;
        loadJobs();
      }
    });

    document.getElementById("ea-tbody")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-ea-act]");
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const act = btn.dataset.eaAct;
      try {
        if (act === "apply") {
          await api("/api/jobs/settings", { method: "PUT", body: JSON.stringify(readSettingsForm()) });
          const run = await api("/api/jobs/apply", { method: "POST", body: JSON.stringify({ job_ids: [id], limit: 1 }) });
          updateBanner(run);
          showToast("Started Easy Apply for selected job.", "success");
        } else if (act === "applied" || act === "skip") {
          await api(`/api/jobs/${id}`, {
            method: "PATCH",
            body: JSON.stringify({ status: act === "applied" ? "applied" : "skipped" }),
          });
          await loadJobs();
        } else if (act === "delete") {
          await api(`/api/jobs/${id}`, { method: "DELETE" });
          await loadJobs();
        }
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  wire();
})();
