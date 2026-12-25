(() => {
  "use strict";

  let activeFlag = null;
  let defaultFlags = ["Priority", "Recruiter", "Hiring Manager", "Follow Up", "Do Not Contact"];
  let customFlags = [];

  function esc(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function renderFlagChips() {
    const row = document.getElementById("flag-presets-row");
    if (!row) return;
    const defaultHtml = defaultFlags
      .map(
        (name) =>
          `<button type="button" class="chip" data-flag-preset="${esc(name)}">${esc(name)}</button>`
      )
      .join("");
    const customHtml = customFlags
      .map(
        (f) =>
          `<span class="chip chip-custom" data-flag-preset="${esc(f.name)}" role="button" tabindex="0">` +
          `${esc(f.name)}` +
          `<span class="chip-delete" data-flag-delete-id="${f.id}" title="Delete custom flag">×</span>` +
          `</span>`
      )
      .join("");
    row.innerHTML = `<span class="chip-hint">Tag:</span>${defaultHtml}${customHtml}`;
  }

  async function loadFlags() {
    try {
      const res = await api("/api/flags");
      if (Array.isArray(res.defaults) && res.defaults.length) defaultFlags = res.defaults;
      if (Array.isArray(res.flags)) customFlags = res.flags;
      renderFlagChips();
    } catch (_) {
      renderFlagChips();
    }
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

  function closeFlagModal() {
    document.getElementById("modal-flag")?.classList.add("hidden");
    activeFlag = null;
  }

  window.openFlagModal = function openFlagModal({ profileUrl, fullName, isFlagged, flagReason, onSaved }) {
    activeFlag = { profileUrl, fullName, onSaved };
    document.getElementById("flag-modal-target").textContent = fullName || profileUrl;
    document.getElementById("flag-reason-input").value = flagReason || "";
    const btnRemove = document.getElementById("btn-flag-remove");
    btnRemove.classList.toggle("hidden", !isFlagged);
    document.getElementById("modal-flag").classList.remove("hidden");
    loadFlags();
  };

  window.followLinkedInProfile = async function followLinkedInProfile({ profileUrl, fullName, btn, onDone }) {
    const prevText = btn ? btn.textContent : "";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Following…";
    }
    try {
      const res = await api("/api/profile/follow", {
        method: "POST",
        body: JSON.stringify({ profile_url: profileUrl, full_name: fullName || "" }),
      });
      const st = res.result?.status;
      showToast(
        res.result?.details || (st === "followed" ? `Followed ${fullName || "profile"}!` : "Done."),
        st === "failed" ? "error" : "success"
      );
      if (st === "followed" || st === "already_following") {
        document.dispatchEvent(new CustomEvent("app:data-synced", { detail: { follow: res.result } }));
      }
      if (typeof onDone === "function") await onDone(res);
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = prevText;
      }
    }
  };

  window.triggerGlobalSync = async function triggerGlobalSync(opts = {}, onDone = null) {
    const btn = document.getElementById("btn-global-sync");
    const prev = btn ? btn.textContent : "";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Syncing…";
    }
    try {
      const res = await api("/api/sync", {
        method: "POST",
        body: JSON.stringify({
          include_new_to_outreach: Boolean(opts.includeNewToOutreach),
          include_outreach_to_network: opts.includeOutreachToNetwork !== false,
        }),
      });
      const s = res.summary || {};
      showToast(
        `Synced: outreach +${s.outreach_updated ?? 0} updated / +${s.outreach_added ?? 0} added, ` +
          `network +${s.network_updated ?? 0} updated / +${s.network_added ?? 0} added, ` +
          `flags ${s.flags_mirrored ?? 0}, accepted ${s.accepted_detected ?? 0}.`,
        "success"
      );
      document.dispatchEvent(new CustomEvent("app:data-synced", { detail: res }));
      if (typeof onDone === "function") await onDone(res);
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = prev;
      }
    }
  };

  function wire() {
    document.getElementById("btn-global-sync")?.addEventListener("click", () => {
      window.triggerGlobalSync({ includeNewToOutreach: false, includeOutreachToNetwork: true });
    });

    document.getElementById("flag-presets-row")?.addEventListener("click", async (e) => {
      const del = e.target.closest("[data-flag-delete-id]");
      if (del) {
        e.stopPropagation();
        const fid = Number(del.dataset.flagDeleteId);
        try {
          const res = await api(`/api/flags/${fid}`, { method: "DELETE" });
          if (Array.isArray(res.flags)) customFlags = res.flags;
          renderFlagChips();
          showToast("Custom flag removed.", "info");
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }
      const chip = e.target.closest("[data-flag-preset]");
      if (chip) {
        document.getElementById("flag-reason-input").value = chip.dataset.flagPreset;
      }
    });

    document.getElementById("flag-presets-row")?.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      const chip = e.target.closest("span[data-flag-preset]");
      if (chip) {
        e.preventDefault();
        document.getElementById("flag-reason-input").value = chip.dataset.flagPreset;
      }
    });

    document.getElementById("btn-flag-add-preset")?.addEventListener("click", async () => {
      const input = document.getElementById("flag-reason-input");
      const name = input.value.trim();
      if (!name) {
        showToast("Type a custom flag name first.", "error");
        input.focus();
        return;
      }
      try {
        const res = await api("/api/flags", {
          method: "POST",
          body: JSON.stringify({ name }),
        });
        if (Array.isArray(res.defaults) && res.defaults.length) defaultFlags = res.defaults;
        if (Array.isArray(res.flags)) customFlags = res.flags;
        renderFlagChips();
        if (res.flag?.name) input.value = res.flag.name;
        showToast(
          res.status === "created"
            ? `Saved custom flag "${res.flag.name}".`
            : `Flag "${res.flag.name}" already exists.`,
          res.status === "created" ? "success" : "info"
        );
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    loadFlags();

    document.getElementById("btn-flag-close")?.addEventListener("click", closeFlagModal);
    document.getElementById("btn-flag-cancel")?.addEventListener("click", closeFlagModal);

    document.getElementById("btn-flag-remove")?.addEventListener("click", async () => {
      if (!activeFlag) return;
      try {
        await api("/api/profile/flag", {
          method: "POST",
          body: JSON.stringify({
            profile_url: activeFlag.profileUrl,
            is_flagged: false,
            flag_reason: "",
          }),
        });
        showToast("Flag removed across all tabs.", "info");
        const cb = activeFlag.onSaved;
        closeFlagModal();
        document.dispatchEvent(new CustomEvent("app:data-synced"));
        if (typeof cb === "function") await cb({ isFlagged: false, flagReason: "" });
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("form-flag")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!activeFlag) return;
      const reason = document.getElementById("flag-reason-input").value.trim();
      try {
        await api("/api/profile/flag", {
          method: "POST",
          body: JSON.stringify({
            profile_url: activeFlag.profileUrl,
            is_flagged: true,
            flag_reason: reason,
          }),
        });
        showToast(reason ? `Flagged as "${reason}" across all tabs.` : "Profile flagged across all tabs.", "success");
        const cb = activeFlag.onSaved;
        closeFlagModal();
        document.dispatchEvent(new CustomEvent("app:data-synced"));
        if (typeof cb === "function") await cb({ isFlagged: true, flagReason: reason });
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  wire();
})();
