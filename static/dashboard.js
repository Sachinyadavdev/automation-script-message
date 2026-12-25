(() => {
  "use strict";

  const dashState = {
    days: 14,
  };

  function esc(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function fmt(n) {
    const num = Number(n ?? 0);
    return Number.isFinite(num) ? num.toLocaleString() : "0";
  }

  function jumpToTab(tabName) {
    const btn = document.querySelector(`.tab[data-tab="${tabName}"]`);
    if (btn) btn.click();
  }

  function renderKpis(k) {
    document.getElementById("dk-outreach-sent").textContent = fmt(k.outreach_sent);
    const outLimit = k.outreach_daily_limit > 0 ? k.outreach_daily_limit : "∞";
    document.getElementById("dk-outreach-sub").textContent =
      `${fmt(k.outreach_pending)} pending · ${k.outreach_sent_today}/${outLimit} today`;

    document.getElementById("dk-accept-rate").textContent = `${k.acceptance_rate ?? 0}%`;
    document.getElementById("dk-accept-sub").textContent =
      `${fmt(k.invites_accepted)} / ${fmt(k.invites_sent)} accepted`;

    document.getElementById("dk-network-reach").textContent = fmt(k.connections_total);
    document.getElementById("dk-network-sub").textContent =
      `${fmt(k.followers_total)} followers · ${fmt(k.with_email)} emails`;

    document.getElementById("dk-rec-rate").textContent = `${k.recruiter_response_rate ?? 0}%`;
    document.getElementById("dk-rec-sub").textContent =
      `${fmt(k.recruiters_positive)} active / ${fmt(k.recruiters_total)} tracked`;

    const bt = k.best_template;
    document.getElementById("dk-best-tpl").textContent = bt ? bt.name : "—";
    document.getElementById("dk-best-tpl-sub").textContent = bt
      ? `${bt.success_rate}% (${bt.success_count}/${bt.sent_count} sent)`
      : "No sends logged yet";

    const br = k.best_resume;
    document.getElementById("dk-best-res").textContent = br ? br.name : "—";
    document.getElementById("dk-best-res-sub").textContent = br
      ? `${br.success_rate}% (${br.success_count}/${br.sent_count} sent)`
      : "No sends logged yet";

    document.getElementById("dash-flagged-followed").textContent =
      `${fmt(k.unique_flagged)} flagged · ${fmt(k.unique_followed)} followed`;
  }

  function renderActivityChart(series) {
    const el = document.getElementById("dash-activity-chart");
    if (!el) return;
    if (!series || !series.length) {
      el.innerHTML = `<div class="empty-state">No activity yet.</div>`;
      return;
    }
    const maxTotal = Math.max(1, ...series.map((d) => d.total_actions || 0));
    const showEvery = series.length > 20 ? 3 : series.length > 12 ? 2 : 1;

    el.innerHTML = series
      .map((d, idx) => {
        const ref = d.referrals_sent || 0;
        const inv = d.invites_sent || 0;
        const rec = d.recruiter_sent || 0;
        const total = ref + inv + rec;
        const refH = (ref / maxTotal) * 100;
        const invH = (inv / maxTotal) * 100;
        const recH = (rec / maxTotal) * 100;
        const tip = `${d.label}: ${ref} referral DM(s), ${inv} invite(s), ${rec} recruiter send(s), ${d.accepted || 0} accepted`;
        const showLbl = idx % showEvery === 0 || idx === series.length - 1;
        return `
          <div class="dash-bar-col" title="${esc(tip)}">
            <span class="dash-bar-total">${total > 0 ? total : ""}</span>
            <div class="dash-bar-stack">
              ${ref > 0 ? `<div class="dash-seg-green" style="height:${refH.toFixed(1)}%"></div>` : ""}
              ${inv > 0 ? `<div class="dash-seg-blue" style="height:${invH.toFixed(1)}%"></div>` : ""}
              ${rec > 0 ? `<div class="dash-seg-amber" style="height:${recH.toFixed(1)}%"></div>` : ""}
            </div>
            <span class="dash-bar-label">${showLbl ? esc(d.label) : ""}</span>
          </div>
        `;
      })
      .join("");
  }

  function renderInsights(items) {
    const el = document.getElementById("dash-insights-list");
    if (!el) return;
    if (!items || !items.length) {
      el.innerHTML = `<div class="empty-state">No action items right now.</div>`;
      return;
    }
    el.innerHTML = items
      .map((it) => {
        const prioCls = `prio-${it.priority || "info"}`;
        const actionBtn =
          it.action_type === "sync"
            ? `<button type="button" class="btn btn-secondary btn-sm" data-dash-sync="1">${esc(it.action_label || "Sync")}</button>`
            : it.action_tab
              ? `<button type="button" class="btn btn-secondary btn-sm" data-jump-tab="${esc(it.action_tab)}">${esc(it.action_label || "Open")}</button>`
              : "";
        return `
          <div class="dash-insight ${prioCls}">
            <div>
              <div class="dash-insight-title">${esc(it.title)}</div>
              <div class="dash-insight-detail">${esc(it.detail)}</div>
            </div>
            ${actionBtn}
          </div>
        `;
      })
      .join("");
  }

  function renderFunnel(funnel) {
    const el = document.getElementById("dash-funnel-list");
    if (!el) return;
    el.innerHTML = (funnel || [])
      .map(
        (f) => `
          <div class="funnel-row">
            <div class="funnel-meta">
              <span>${esc(f.label)}</span>
              <strong>${fmt(f.count)} (${f.pct ?? 0}%)</strong>
            </div>
            <div class="progress-track">
              <div class="progress-fill ${esc(f.color || "fill-blue")}" style="width:${Math.min(100, f.pct || 0).toFixed(1)}%"></div>
            </div>
          </div>
        `
      )
      .join("");
  }

  function renderSyncHealth(h, k) {
    const el = document.getElementById("dash-sync-health");
    if (!el) return;
    const syncedNote = h.last_network_sync
      ? `${h.last_network_sync.replace("T", " ").slice(0, 16)} UTC`
      : "Never synced";
    el.innerHTML = `
      <div class="dash-health-item">
        <span class="stat-label">Matched in Both DBs</span>
        <div class="dash-health-val accent-green">${fmt(h.in_both)}</div>
      </div>
      <div class="dash-health-item">
        <span class="stat-label">Only in Outreach Queue</span>
        <div class="dash-health-val accent-amber">${fmt(h.only_in_outreach)}</div>
      </div>
      <div class="dash-health-item">
        <span class="stat-label">Only in Network Contacts</span>
        <div class="dash-health-val accent-blue">${fmt(h.only_in_network)}</div>
      </div>
      <div class="dash-health-item">
        <span class="stat-label">Unlocked Emails / Phones</span>
        <div class="dash-health-val">${fmt(k.with_email)} / ${fmt(k.with_phone)}</div>
      </div>
      <div class="dash-health-item" style="grid-column:1/-1;display:flex;justify-content:space-between;align-items:center;">
        <div>
          <span class="stat-label">Last Network Count Sync</span>
          <div class="muted" style="font-size:12.5px;margin-top:2px;">${esc(h.profile_name || "LinkedIn Profile")} · ${esc(syncedNote)}</div>
        </div>
        <span class="pill ${h.only_in_outreach > 0 ? "pill-amber" : "pill-green"}">${h.only_in_outreach > 0 ? "Sync Recommended" : "In Sync"}</span>
      </div>
    `;
  }

  function renderLeaderboard(containerId, items, kind) {
    const el = document.getElementById(containerId);
    if (!el) return;
    if (!items || !items.length) {
      el.innerHTML = `<div class="empty-state">No ${kind === "template" ? "templates" : "resumes"} added yet.</div>`;
      return;
    }
    el.innerHTML = items
      .map((item, idx) => {
        const sent = Number(item.sent_count || 0);
        const succ = Number(item.success_count || 0);
        const rate = Number(item.success_rate || 0);
        const tag = kind === "template" ? item.category : item.role_type;
        const winner = idx === 0 && sent >= 3 ? `<span class="pill pill-green">Top Performer</span>` : "";
        return `
          <div class="dash-rank-row">
            <div class="dash-rank-top">
              <div style="display:flex;align-items:center;gap:6px;min-width:0;">
                <strong style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(item.name)}</strong>
                ${tag ? `<span class="pill pill-muted">${esc(String(tag).replaceAll("_", " "))}</span>` : ""}
                ${winner}
              </div>
              <span style="white-space:nowrap;font-variant-numeric:tabular-nums;"><strong>${sent > 0 ? `${rate.toFixed(1)}%` : "—"}</strong> <span class="muted">(${succ}/${sent})</span></span>
            </div>
            <div class="progress-track">
              <div class="progress-fill ${rate >= 25 ? "fill-green" : "fill-blue"}" style="width:${sent > 0 ? Math.min(100, rate).toFixed(1) : 0}%"></div>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function renderCompanies(rows) {
    const tbody = document.getElementById("dash-companies-tbody");
    if (!tbody) return;
    if (!rows || !rows.length) {
      tbody.innerHTML = `<tr><td colspan="4" class="empty-state">No company data yet. Run Contact Info enrichment or sync your connections.</td></tr>`;
      return;
    }
    tbody.innerHTML = rows
      .map(
        (r) => `
          <tr>
            <td><strong>${esc(r.company)}</strong></td>
            <td>${fmt(r.contacts)}</td>
            <td>${fmt(r.referrals_sent)}</td>
            <td>${r.coverage_pct}%</td>
          </tr>
        `
      )
      .join("");
  }

  function renderFlags(rows) {
    const el = document.getElementById("dash-flags-list");
    if (!el) return;
    if (!rows || !rows.length) {
      el.innerHTML = `<div class="empty-state">No flagged profiles yet. Use the <strong>Flag</strong> button on any row to categorize priority leads.</div>`;
      return;
    }
    const maxCount = Math.max(1, ...rows.map((r) => r.count || 0));
    el.innerHTML = rows
      .map((r) => {
        const pct = (r.count / maxCount) * 100;
        return `
          <div class="dash-rank-row">
            <div class="dash-rank-top">
              <span><span class="pill pill-flag">⚑ ${esc(r.reason)}</span></span>
              <strong>${fmt(r.count)}</strong>
            </div>
            <div class="progress-track">
              <div class="progress-fill fill-amber" style="width:${pct.toFixed(1)}%"></div>
            </div>
          </div>
        `;
      })
      .join("");
  }

  async function loadDashboard() {
    const res = await fetch(`/api/dashboard?days=${dashState.days}`);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || "Failed to load dashboard analytics.");

    renderKpis(data.kpis || {});
    renderActivityChart(data.daily_series || []);
    renderInsights(data.insights || []);
    renderFunnel(data.funnel || []);
    renderSyncHealth(data.sync_health || {}, data.kpis || {});
    renderLeaderboard("dash-tpl-leaderboard", data.template_leaderboard || [], "template");
    renderLeaderboard("dash-res-leaderboard", data.resume_leaderboard || [], "resume");
    renderCompanies(data.top_companies || []);
    renderFlags(data.flag_breakdown || []);

    const ts = (data.generated_at || "").replace("T", " ").slice(0, 19);
    const updEl = document.getElementById("dash-updated-at");
    if (updEl && ts) {
      updEl.textContent = `Unified strategy snapshot updated ${ts} UTC across all modules.`;
    }
  }

  function wire() {
    document.querySelectorAll('.tab[data-tab="dashboard"]').forEach((b) => {
      b.addEventListener("click", () => loadDashboard().catch(() => {}));
    });

    document.getElementById("dash-days-select")?.addEventListener("change", (e) => {
      dashState.days = Number(e.target.value) || 14;
      loadDashboard().catch(() => {});
    });

    document.getElementById("btn-dash-refresh")?.addEventListener("click", () => {
      loadDashboard().catch(() => {});
    });

    document.getElementById("btn-dash-sync")?.addEventListener("click", () => {
      if (typeof window.triggerGlobalSync === "function") {
        window.triggerGlobalSync({ includeNewToOutreach: false, includeOutreachToNetwork: true });
      }
    });

    document.getElementById("panel-dashboard")?.addEventListener("click", (e) => {
      const jump = e.target.closest("[data-jump-tab]");
      if (jump) {
        jumpToTab(jump.dataset.jumpTab);
        return;
      }
      const syncBtn = e.target.closest("[data-dash-sync]");
      if (syncBtn && typeof window.triggerGlobalSync === "function") {
        window.triggerGlobalSync({ includeNewToOutreach: false, includeOutreachToNetwork: true });
      }
    });

    document.addEventListener("app:data-synced", () => {
      loadDashboard().catch(() => {});
    });
    document.addEventListener("app:templates-updated", () => {
      loadDashboard().catch(() => {});
    });

    loadDashboard().catch(() => {});
  }

  wire();
})();
