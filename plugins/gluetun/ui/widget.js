"use strict";

(function () {
  var POLL_INTERVAL_MS = 30000;
  var state = {
    bridge: null,
    ipVisible: false,
    pollTimer: null,
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function render(st) {
    var pill = byId("w-pill");
    if (st.connected) {
      pill.className = "status-pill ok";
      pill.textContent = "Connected";
    } else if (st.state === "fail_closed") {
      pill.className = "status-pill fail";
      pill.textContent = "Fail-Closed";
    } else if (st.state === "connecting") {
      pill.className = "status-pill warn";
      pill.textContent = "Connecting";
    } else {
      pill.className = "status-pill";
      pill.textContent = st.state || "Disabled";
    }
    byId("w-ip").textContent = st.public_ip || "Unavailable";
    byId("w-country").textContent = st.country || "Unknown";
    byId("w-proxied").textContent = String(st.proxied_count || 0);
    byId("w-blocked").textContent = String(st.blocked_count || 0);
  }

  async function refresh() {
    if (!state.bridge) return;
    try {
      var res = await state.bridge.callAction("get_status", {}, state.bridge.config || {});
      render((res && res.status) || {});
    } catch (_err) {
      byId("w-pill").textContent = "Error";
    }
  }

  function startPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
    }
    state.pollTimer = setInterval(function () {
      if (!document.hidden) {
        void refresh();
      }
    }, POLL_INTERVAL_MS);
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) {
        void refresh();
      }
    });
  }

  async function boot() {
    byId("w-toggle-ip").addEventListener("click", function () {
      state.ipVisible = !state.ipVisible;
      byId("w-ip").classList.toggle("blurred", !state.ipVisible);
      byId("w-toggle-ip").textContent = state.ipVisible ? "Hide" : "Show";
    });
    byId("w-reconnect").addEventListener("click", async function () {
      if (!state.bridge) return;
      byId("w-reconnect").disabled = true;
      try {
        await state.bridge.callAction("reconnect", {}, state.bridge.config || {});
        await refresh();
      } finally {
        byId("w-reconnect").disabled = false;
      }
    });
    if (!window.BazarrPluginUI) return;
    try {
      state.bridge = await window.BazarrPluginUI.connect();
      if (typeof state.bridge.onUpdate === "function") {
        state.bridge.onUpdate(function () {
          void refresh();
        });
      }
      await refresh();
      startPolling();
    } catch (_err) {
      byId("w-pill").textContent = "Offline";
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, { once: true });
  } else {
    void boot();
  }
})();
