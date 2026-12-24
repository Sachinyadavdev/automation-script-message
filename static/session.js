(() => {
  "use strict";

  let pollTimer = null;
  let wasBusy = false;

  function esc(v) {
    return String(v ?? "")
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

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
    return data;
  }

  function renderSession(session) {
    if (!session) return;
    const topBadge = document.getElementById("session-topbar-badge");
    const box = document.getElementById("session-account-card");
    const btnLogin = document.getElementById("btn-pw-login");
    const btnLogout = document.getElementById("btn-pw-logout");
    const btnCheck = document.getElementById("btn-pw-check");
    const topLogout = document.getElementById("btn-top-logout");
    const topLogin = document.getElementById("btn-top-login");

    const busy = Boolean(session.busy);
    const loggedIn = Boolean(session.logged_in);
    const displayName =
      session.full_name ||
      (session.profile_url ? session.profile_url.replace(/^https?:\/\/(www\.)?linkedin\.com\/in\//i, "").replace(/\/$/, "") : "") ||
      "Signed in";

    if (topBadge) {
      if (busy) {
        topBadge.className = "pill pill-amber";
        topBadge.textContent = session.busy_message || "LinkedIn: Checking…";
      } else if (loggedIn) {
        topBadge.className = "pill pill-green";
        topBadge.textContent = `Account: ${displayName}`;
        topBadge.title = session.profile_url || displayName;
      } else {
        topBadge.className = "pill pill-red";
        topBadge.textContent = "Account: Not signed in";
      }
    }

    if (topLogin) topLogin.classList.toggle("hidden", loggedIn || busy);
    if (topLogout) topLogout.classList.toggle("hidden", !loggedIn || busy);

    if (box) {
      if (busy) {
        box.className = "alert alert-info";
        box.innerHTML = `<strong>${esc(session.busy_action === "login" ? "Waiting for LinkedIn login…" : "Checking session…")}</strong><br>${esc(session.busy_message || "")}`;
      } else if (loggedIn) {
        const urlHtml = session.profile_url
          ? `<a href="${esc(session.profile_url)}" target="_blank" rel="noopener" class="contact-link">${esc(session.profile_url)} ↗</a>`
          : "";
        const checked = session.checked_at ? `<div class="muted" style="margin-top:4px;">Verified: ${esc(session.checked_at.replace("T", " ").slice(0, 19))} UTC</div>` : "";
        box.className = "alert alert-success";
        box.innerHTML = `
          <div><strong>Logged in as: ${esc(displayName)}</strong></div>
          ${session.headline ? `<div class="muted">${esc(session.headline)}</div>` : ""}
          ${urlHtml ? `<div style="margin-top:2px;">${urlHtml}</div>` : ""}
          ${checked}
        `;
      } else {
        box.className = "alert alert-warning";
        box.innerHTML = `<strong>Not signed into LinkedIn.</strong> Click <em>Login to LinkedIn</em> to open Chrome and sign in manually (session saves and closes automatically once signed in).`;
      }
    }

    if (btnLogin) btnLogin.disabled = busy;
    if (btnCheck) btnCheck.disabled = busy;
    if (btnLogout) btnLogout.disabled = busy || (!loggedIn && !session.has_saved_profile);

    if (busy) {
      wasBusy = true;
      schedulePoll();
    } else {
      if (wasBusy) {
        wasBusy = false;
        if (session.last_error) {
          showToast(session.last_error, "error");
        } else if (loggedIn) {
          showToast(`Signed into LinkedIn as ${displayName}.`, "success");
        } else {
          showToast("LinkedIn session is signed out.", "info");
        }
      }
      if (pollTimer) {
        clearTimeout(pollTimer);
        pollTimer = null;
      }
    }
  }

  function schedulePoll() {
    if (pollTimer) clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => {
      try {
        const data = await api("/api/session");
        renderSession(data.session);
      } catch (_) {
        // ignore transient poll error
      }
    }, 1500);
  }

  async function refreshSessionState() {
    try {
      const data = await api("/api/session");
      renderSession(data.session);
    } catch (_) {
      // silent if server restarting
    }
  }

  async function startLogin() {
    try {
      const data = await api("/api/session/login", { method: "POST", body: "{}" });
      renderSession(data.session);
      showToast("Opened LinkedIn login window. Sign in manually — it closes automatically when done.", "info");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function checkSession() {
    try {
      const data = await api("/api/session/check", { method: "POST", body: "{}" });
      renderSession(data.session);
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function logoutSession() {
    if (!confirm("Log out of LinkedIn and clear the saved browser session? (Your contacts, messages, and analytics databases will NOT be deleted.)")) {
      return;
    }
    try {
      const data = await api("/api/session/logout", { method: "POST", body: "{}" });
      renderSession(data.session);
      showToast("Logged out of LinkedIn and cleared saved session.", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function wire() {
    document.getElementById("btn-pw-login")?.addEventListener("click", startLogin);
    document.getElementById("btn-top-login")?.addEventListener("click", startLogin);
    document.getElementById("btn-pw-check")?.addEventListener("click", checkSession);
    document.getElementById("btn-pw-logout")?.addEventListener("click", logoutSession);
    document.getElementById("btn-top-logout")?.addEventListener("click", logoutSession);
    refreshSessionState();
  }

  wire();
})();
