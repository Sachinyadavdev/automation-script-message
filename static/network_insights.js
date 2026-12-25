(() => {
  "use strict";

  // Completely isolated frontend controller for the "My Network & Contacts" tab.
  const ni = {
    relation: "all",
    search: "",
    hasEmail: false,
    hasPhone: false,
    flaggedOnly: false,
    page: 1,
    pageSize: 50,
    total: 0,
    totalPages: 1,
    people: [],
    pollTimer: null,
    wasRunning: false,
    activeDetailId: null,
    activeDetailPerson: null,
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
    const container = document.getElementById("toast-container");
    if (!container) return;
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    container.appendChild(el);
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

  function fmtNum(val) {
    if (val === null || val === undefined || val === "") return "—";
    const n = Number(val);
    return Number.isFinite(n) ? n.toLocaleString() : String(val);
  }

  function renderStats(stats) {
    if (!stats) return;
    document.getElementById("ni-stat-conn").textContent = fmtNum(stats.loaded_connections ?? 0);
    document.getElementById("ni-stat-foll").textContent = fmtNum(stats.loaded_followers ?? 0);
    document.getElementById("ni-stat-desig").textContent = fmtNum(stats.with_designation ?? 0);
    document.getElementById("ni-stat-email").textContent = fmtNum(stats.with_email ?? 0);
    document.getElementById("ni-stat-phone").textContent = fmtNum(stats.with_phone ?? 0);
    document.getElementById("ni-stat-checked").textContent = fmtNum(stats.contact_info_loaded ?? 0);

    const snap = stats.snapshot;
    if (snap) {
      document.getElementById("ni-profile-name").textContent = snap.full_name || "Your LinkedIn Profile";
      document.getElementById("ni-profile-headline").textContent =
        snap.headline || "Profile counts synced from LinkedIn.";
      document.getElementById("ni-profile-synced").textContent =
        snap.synced_at ? `Last synced: ${snap.synced_at.replace("T", " ").slice(0, 19)} UTC` : "";
      document.getElementById("ni-total-followers").textContent =
        snap.followers_count !== null && snap.followers_count !== undefined
          ? fmtNum(snap.followers_count)
          : snap.followers_text || "—";
      document.getElementById("ni-total-connections").textContent =
        snap.connections_count !== null && snap.connections_count !== undefined
          ? fmtNum(snap.connections_count)
          : snap.connections_text || "—";
    }
  }

  function renderTable() {
    const tbody = document.getElementById("ni-tbody");
    if (!ni.people.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-state">No profiles match this view. Click <strong>Load All Connections</strong>, <strong>Load All Followers</strong>, or <strong>Import CSV</strong>.</td></tr>`;
    } else {
      tbody.innerHTML = ni.people
        .map((p) => {
          const typePill =
            p.relation_type === "follower"
              ? `<span class="pill pill-blue">follower</span>`
              : `<span class="pill pill-green">connection</span>`;
          const contactLines = [];
          if (p.email) contactLines.push(`<div><strong>Email:</strong> ${esc(p.email)}</div>`);
          if (p.phone) contactLines.push(`<div><strong>Phone:</strong> ${esc(p.phone)}</div>`);
          if (p.website) contactLines.push(`<div class="muted">${esc(p.website.slice(0, 48))}</div>`);
          if (!contactLines.length) {
            contactLines.push(
              p.contact_info_loaded
                ? `<span class="muted">Not shared</span>`
                : `<span class="muted">Not checked yet</span>`
            );
          }

          const flagPill = p.is_flagged
            ? `<span class="pill pill-flag" title="${esc(p.flag_reason || "Flagged")}">⚑ ${esc(p.flag_reason || "Flagged")}</span>`
            : "";
          const isFollowing = p.follow_status === "followed" || p.follow_status === "already_following";
          const followPill = isFollowing
            ? `<span class="pill pill-info">Following</span>`
            : p.follow_status === "failed"
              ? `<span class="pill pill-red">follow failed</span>`
              : "";

          return `
            <tr>
              <td>
                <div class="contact-name">${esc(p.full_name || "Unnamed")}</div>
                <a class="contact-link" href="${esc(p.profile_url)}" target="_blank" rel="noopener">Open profile ↗</a>
                ${flagPill || followPill ? `<div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:4px;">${flagPill}${followPill}</div>` : ""}
              </td>
              <td>${typePill}</td>
              <td>
                <div>${esc(p.designation || "—")}</div>
                ${p.company ? `<div class="muted">${esc(p.company)}</div>` : ""}
              </td>
              <td class="muted">${esc(p.location || "—")}</td>
              <td style="font-size:12.5px;">${contactLines.join("")}</td>
              <td class="col-actions">
                <div class="row-actions">
                  ${!isFollowing ? `<button class="btn btn-secondary btn-sm" data-ni-act="follow" data-id="${p.id}">Follow</button>` : ""}
                  <button class="btn btn-secondary btn-sm${p.is_flagged ? " btn-flagged" : ""}" data-ni-act="flag" data-id="${p.id}">${p.is_flagged ? "⚑ Flagged" : "Flag"}</button>
                  <button class="btn btn-secondary btn-sm" data-ni-act="view" data-id="${p.id}">Details</button>
                  <button class="btn btn-ghost btn-sm" data-ni-act="delete" data-id="${p.id}" title="Remove">×</button>
                </div>
              </td>
            </tr>
          `;
        })
        .join("");
    }

    const info = document.getElementById("ni-page-info");
    const lbl = document.getElementById("ni-page-label");
    if (ni.total === 0) {
      info.textContent = "Showing 0 profiles";
    } else {
      const start = (ni.page - 1) * ni.pageSize + 1;
      const end = Math.min(ni.total, start + ni.people.length - 1);
      info.textContent = `Showing ${start.toLocaleString()}–${end.toLocaleString()} of ${ni.total.toLocaleString()} profiles`;
    }
    lbl.textContent = `Page ${ni.page} / ${ni.totalPages}`;
    document.getElementById("btn-ni-prev").disabled = ni.page <= 1;
    document.getElementById("btn-ni-next").disabled = ni.page >= ni.totalPages;
    document.getElementById("link-ni-export").href = `/api/insights/export?relation=${encodeURIComponent(ni.relation)}`;
  }

  function updateJobBanner(job) {
    const banner = document.getElementById("ni-job-banner");
    const title = document.getElementById("ni-job-title");
    const detail = document.getElementById("ni-job-detail");
    const spinner = document.getElementById("ni-spinner");
    const stopBtn = document.getElementById("btn-ni-stop");

    if (job && job.running) {
      ni.wasRunning = true;
      banner.classList.remove("hidden");
      spinner.classList.remove("hidden");
      stopBtn.classList.remove("hidden");
      title.textContent = `${job.action.replaceAll("_", " ")} (${job.progress}/${job.total || "?"})`;
      detail.textContent = job.message || "";
      schedulePoll();
    } else {
      if (ni.wasRunning) {
        ni.wasRunning = false;
        loadPeople();
        if (job && job.last_error) {
          showToast(job.last_error, "error");
        } else if (job && job.message) {
          showToast(job.message, "success");
        }
      }
      if (job && job.last_error) {
        banner.classList.remove("hidden");
        spinner.classList.add("hidden");
        stopBtn.classList.add("hidden");
        title.textContent = "Last sync stopped with error";
        detail.textContent = job.last_error;
      } else {
        banner.classList.add("hidden");
      }
      if (ni.pollTimer) {
        clearTimeout(ni.pollTimer);
        ni.pollTimer = null;
      }
    }
  }

  function schedulePoll() {
    if (ni.pollTimer) clearTimeout(ni.pollTimer);
    ni.pollTimer = setTimeout(async () => {
      try {
        const st = await api("/api/insights/state");
        renderStats(st.stats);
        updateJobBanner(st.job);
        if (st.job && st.job.running) await loadPeople();
      } catch (_) {
        // ignore transient polling error
      }
    }, 1500);
  }

  async function loadPeople() {
    const qs =
      `relation=${encodeURIComponent(ni.relation)}` +
      `&search=${encodeURIComponent(ni.search)}` +
      `&has_email=${ni.hasEmail ? "1" : "0"}` +
      `&has_phone=${ni.hasPhone ? "1" : "0"}` +
      `&flagged_only=${ni.flaggedOnly ? "1" : "0"}` +
      `&page=${ni.page}&page_size=${ni.pageSize}`;
    const res = await api(`/api/insights/people?${qs}`);
    ni.people = res.people || [];
    ni.total = res.total ?? 0;
    ni.page = res.page ?? 1;
    ni.totalPages = res.total_pages ?? 1;
    renderStats(res.stats);
    renderTable();
  }

  async function loadStateAndPeople() {
    const [st] = await Promise.all([api("/api/insights/state"), loadPeople()]);
    renderStats(st.stats);
    updateJobBanner(st.job);
  }

  function openDetailModal(person) {
    ni.activeDetailId = person.id;
    ni.activeDetailPerson = person;
    document.getElementById("ni-detail-title").textContent = person.full_name || "Contact Details";
    document.getElementById("ni-detail-sub").textContent = `${person.relation_type} • ${person.designation || "No headline"}`;
    document.getElementById("ni-detail-link").href = person.profile_url;

    const flagBtn = document.getElementById("btn-ni-detail-flag");
    if (flagBtn) {
      flagBtn.textContent = person.is_flagged ? "⚑ Flagged" : "Flag";
      flagBtn.classList.toggle("btn-flagged", Boolean(person.is_flagged));
    }
    const followBtn = document.getElementById("btn-ni-detail-follow");
    const isFollowing = person.follow_status === "followed" || person.follow_status === "already_following";
    if (followBtn) {
      followBtn.textContent = isFollowing ? "Following" : "Follow";
      followBtn.disabled = isFollowing;
    }

    const followLabel =
      person.follow_status && person.follow_status !== "none"
        ? person.follow_status.replaceAll("_", " ")
        : "Not followed";
    const rows = [
      ["Full Name", person.full_name],
      ["Designation", person.designation],
      ["Company", person.company],
      ["Location", person.location],
      ["Email", person.email],
      ["Phone", person.phone],
      ["Website", person.website],
      ["Address", person.address],
      ["Birthday", person.birthday],
      ["Twitter / X", person.twitter],
      ["Connected On", person.connected_on],
      ["Flagged", person.is_flagged ? (person.flag_reason ? `Yes — ${person.flag_reason}` : "Yes") : "No"],
      ["Follow Status", followLabel],
      ["Followed At", person.followed_at ? person.followed_at.replace("T", " ").slice(0, 19) + " UTC" : ""],
      ["Last Synced", person.last_synced_at ? person.last_synced_at.replace("T", " ").slice(0, 19) + " UTC" : ""],
      ["Note / Error", person.contact_info_error],
    ];
    document.getElementById("ni-detail-body").innerHTML = rows
      .map(
        ([k, v]) =>
          `<div class="ni-detail-key">${esc(k)}</div><div class="ni-detail-val">${esc(v || "—")}</div>`
      )
      .join("");
    document.getElementById("modal-ni-detail").classList.remove("hidden");
  }

  function wire() {
    // Load when clicking the My Network & Contacts tab
    document.querySelectorAll('.tab[data-tab="network"]').forEach((btn) => {
      btn.addEventListener("click", () => loadStateAndPeople().catch((err) => showToast(err.message, "error")));
    });

    document.getElementById("btn-ni-sync-stats").addEventListener("click", async () => {
      try {
        const job = await api("/api/insights/sync-stats", { method: "POST", body: "{}" });
        updateJobBanner(job);
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("btn-ni-load-connections").addEventListener("click", async () => {
      try {
        const maxItems = Number(document.getElementById("ni-list-limit").value) || 250;
        const job = await api("/api/insights/load-connections", {
          method: "POST",
          body: JSON.stringify({ max_items: maxItems, max_scrolls: Math.max(20, Math.ceil(maxItems / 8)) }),
        });
        updateJobBanner(job);
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("btn-ni-load-followers").addEventListener("click", async () => {
      try {
        const maxItems = Number(document.getElementById("ni-list-limit").value) || 250;
        const job = await api("/api/insights/load-followers", {
          method: "POST",
          body: JSON.stringify({ max_items: maxItems, max_scrolls: Math.max(20, Math.ceil(maxItems / 8)) }),
        });
        updateJobBanner(job);
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("btn-ni-enrich").addEventListener("click", async () => {
      try {
        const limit = Number(document.getElementById("ni-enrich-limit").value) || 20;
        const relation = ni.relation === "all" ? "connection" : ni.relation;
        const job = await api("/api/insights/enrich-contacts", {
          method: "POST",
          body: JSON.stringify({ relation, limit }),
        });
        updateJobBanner(job);
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("btn-ni-follow-batch").addEventListener("click", async () => {
      try {
        const limit = Number(document.getElementById("ni-enrich-limit").value) || 15;
        const job = await api("/api/insights/follow-batch", {
          method: "POST",
          body: JSON.stringify({
            relation: ni.relation,
            limit,
            flagged_only: ni.flaggedOnly,
          }),
        });
        updateJobBanner(job);
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("btn-ni-stop").addEventListener("click", async () => {
      await api("/api/insights/stop", { method: "POST", body: "{}" });
      showToast("Stopping Network Insights sync…");
    });

    document.getElementById("btn-ni-clear").addEventListener("click", async () => {
      if (!confirm("Clear all loaded connections, followers, and profile counts from My Network & Contacts? (Your Outreach Queue and Connection Requests will NOT be affected.)")) {
        return;
      }
      try {
        const res = await api("/api/insights/clear", { method: "POST", body: JSON.stringify({ relation: "all" }) });
        ni.page = 1;
        await loadStateAndPeople();
        showToast(`Cleared ${res.deleted} record(s).`, "info");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("file-ni-import").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      try {
        const buf = await file.arrayBuffer();
        const bytes = new Uint8Array(buf);
        let binary = "";
        for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i]);
        const relationType = ni.relation === "follower" ? "follower" : "connection";
        const res = await api("/api/insights/import", {
          method: "POST",
          body: JSON.stringify({ filename: file.name, content_b64: btoa(binary), relation_type: relationType }),
        });
        const s = res.summary;
        showToast(`Imported ${s.inserted} new, updated ${s.updated}, skipped ${s.skipped_invalid} invalid.`, "success");
        await loadPeople();
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        e.target.value = "";
      }
    });

    let searchTimer = null;
    document.getElementById("ni-search").addEventListener("input", (e) => {
      ni.search = e.target.value;
      ni.page = 1;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(loadPeople, 220);
    });
    document.getElementById("ni-relation-filter").addEventListener("change", (e) => {
      ni.relation = e.target.value;
      ni.page = 1;
      loadPeople();
    });
    document.getElementById("ni-filter-email").addEventListener("change", (e) => {
      ni.hasEmail = e.target.checked;
      ni.page = 1;
      loadPeople();
    });
    document.getElementById("ni-filter-phone").addEventListener("change", (e) => {
      ni.hasPhone = e.target.checked;
      ni.page = 1;
      loadPeople();
    });
    document.getElementById("ni-filter-flagged").addEventListener("change", (e) => {
      ni.flaggedOnly = e.target.checked;
      ni.page = 1;
      loadPeople();
    });
    document.getElementById("btn-ni-prev").addEventListener("click", () => {
      if (ni.page > 1) {
        ni.page -= 1;
        loadPeople();
      }
    });
    document.getElementById("btn-ni-next").addEventListener("click", () => {
      if (ni.page < ni.totalPages) {
        ni.page += 1;
        loadPeople();
      }
    });

    document.getElementById("ni-tbody").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-ni-act]");
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const act = btn.dataset.niAct;
      const person = ni.people.find((p) => p.id === id);
      try {
        if (act === "view" && person) {
          openDetailModal(person);
        } else if (act === "flag" && person) {
          window.openFlagModal({
            profileUrl: person.profile_url,
            fullName: person.full_name,
            isFlagged: Boolean(person.is_flagged),
            flagReason: person.flag_reason || "",
          });
        } else if (act === "follow" && person) {
          await window.followLinkedInProfile({
            profileUrl: person.profile_url,
            fullName: person.full_name,
            btn,
          });
        } else if (act === "delete") {
          await api(`/api/insights/people/${id}`, { method: "DELETE" });
          await loadPeople();
        }
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    ["btn-ni-detail-close", "btn-ni-detail-ok"].forEach((id) => {
      document.getElementById(id).addEventListener("click", () => {
        document.getElementById("modal-ni-detail").classList.add("hidden");
      });
    });

    document.getElementById("btn-ni-detail-flag").addEventListener("click", () => {
      const p = ni.activeDetailPerson;
      if (!p) return;
      window.openFlagModal({
        profileUrl: p.profile_url,
        fullName: p.full_name,
        isFlagged: Boolean(p.is_flagged),
        flagReason: p.flag_reason || "",
        onSaved: (saved) => {
          if (saved && ni.activeDetailPerson && ni.activeDetailPerson.id === p.id) {
            ni.activeDetailPerson = {
              ...ni.activeDetailPerson,
              is_flagged: saved.isFlagged ? 1 : 0,
              flag_reason: saved.isFlagged ? saved.flagReason : "",
            };
            openDetailModal(ni.activeDetailPerson);
          }
        },
      });
    });

    document.getElementById("btn-ni-detail-follow").addEventListener("click", async () => {
      const p = ni.activeDetailPerson;
      if (!p) return;
      const btn = document.getElementById("btn-ni-detail-follow");
      await window.followLinkedInProfile({
        profileUrl: p.profile_url,
        fullName: p.full_name,
        btn,
        onDone: (res) => {
          const st = res.result?.status;
          if (st && st !== "failed" && ni.activeDetailPerson && ni.activeDetailPerson.id === p.id) {
            ni.activeDetailPerson = {
              ...ni.activeDetailPerson,
              follow_status: st,
              followed_at: res.result?.followed_at || new Date().toISOString(),
            };
            openDetailModal(ni.activeDetailPerson);
          }
        },
      });
    });

    document.getElementById("btn-ni-fetch-one").addEventListener("click", async () => {
      if (!ni.activeDetailId) return;
      const btn = document.getElementById("btn-ni-fetch-one");
      const prevText = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Fetching…";
      try {
        const res = await api(`/api/insights/people/${ni.activeDetailId}/fetch`, { method: "POST", body: "{}" });
        openDetailModal(res.person);
        renderStats(res.stats);
        await loadPeople();
        showToast("Contact details loaded from LinkedIn!", "success");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = prevText;
      }
    });

    document.addEventListener("app:data-synced", () => {
      loadPeople().catch(() => {});
    });
  }

  wire();
})();
