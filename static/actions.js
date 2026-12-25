(() => {
  "use strict";

  let activeFlag = null;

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

    document.querySelectorAll("[data-flag-preset]").forEach((chip) => {
      chip.addEventListener("click", () => {
        document.getElementById("flag-reason-input").value = chip.dataset.flagPreset;
      });
    });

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
