"use strict";

(function () {
  var state = {
    bridge: null,
    ipVisible: false,
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function clearNode(node) {
    while (node && node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function setBanner(text, tone) {
    var el = byId("status-banner");
    el.className = "banner" + (tone ? " banner-" + tone : "");
    el.textContent = text;
    el.classList.remove("hidden");
  }

  function renderStatus(res) {
    var st = (res && res.status) || {};
    var details = st.details || {};
    var pill = byId("status-pill");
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

    byId("val-exit-ip").textContent = st.public_ip || "Unavailable";
    var locParts = [st.city, st.region, st.country].filter(Boolean);
    byId("val-location").textContent = locParts.length ? locParts.join(", ") : "Unknown";
    byId("val-provider").textContent = (details.provider || "None") + " (" + (st.mode || "disabled") + ")";
    byId("val-kill-switch").textContent = st.kill_switch ? "ON (Fail-Closed)" : "OFF";
    byId("cnt-proxied").textContent = String(st.proxied_count || 0);
    byId("cnt-bypassed").textContent = String(st.bypassed_count || 0);
    byId("cnt-blocked").textContent = String(st.blocked_count || 0);

    var compBox = byId("companion-chips");
    clearNode(compBox);
    var companions = Array.isArray(details.companions) ? details.companions : [];
    if (companions.length === 0) {
      var noneChip = document.createElement("span");
      noneChip.className = "chip";
      noneChip.textContent = "No isolated companion containers attached";
      compBox.appendChild(noneChip);
    } else {
      companions.forEach(function (c) {
        var chip = document.createElement("span");
        chip.className = "chip";
        chip.textContent = (c.plugin_id || "service") + ": " + (c.egress_isolated ? "VPN isolated" : "bypass");
        compBox.appendChild(chip);
      });
    }
  }

  async function refresh() {
    if (!state.bridge) return;
    try {
      var res = await state.bridge.callAction("get_status", {}, state.bridge.config || {});
      renderStatus(res);
    } catch (err) {
      setBanner(err && err.message ? err.message : "Failed to fetch VPN status.", "error");
    }
  }

  async function reconnect() {
    if (!state.bridge) return;
    setBanner("Reconnecting Gluetun tunnel...", "warn");
    try {
      var res = await state.bridge.callAction("reconnect", {}, state.bridge.config || {});
      setBanner(res.message || "Reconnect requested.", res.ok ? "ok" : "error");
      await refresh();
    } catch (err) {
      setBanner(err && err.message ? err.message : "Reconnect failed.", "error");
    }
  }

  async function emergencyPause() {
    if (!state.bridge) return;
    try {
      var res = await state.bridge.callAction("emergency_pause", {}, state.bridge.config || {});
      setBanner(res.message || "Routing paused.", "warn");
      await refresh();
    } catch (err) {
      setBanner(err && err.message ? err.message : "Could not pause routing.", "error");
    }
  }

  async function switchLocation() {
    if (!state.bridge) return;
    var country = byId("switch-country").value.trim();
    var city = byId("switch-city").value.trim();
    try {
      var updatedConfig = Object.assign({}, state.bridge.config || {}, {
        server_countries: country,
        server_cities: city,
      });
      await state.bridge.save(updatedConfig);
      var res = await state.bridge.callAction(
        "switch_location",
        { server_countries: country, server_cities: city },
        updatedConfig
      );
      setBanner(res.message || "Location updated.", res.ok ? "ok" : "warn");
      await refresh();
    } catch (err) {
      setBanner(err && err.message ? err.message : "Failed to switch location.", "error");
    }
  }

  async function testRoute() {
    if (!state.bridge) return;
    var url = byId("route-test-input").value.trim();
    var out = byId("route-test-output");
    if (!url) {
      out.className = "banner banner-warn";
      out.textContent = "Enter a hostname or URL to test.";
      out.classList.remove("hidden");
      return;
    }
    try {
      var res = await state.bridge.callAction("test_route", { url: url }, state.bridge.config || {});
      var decision = String(res.decision || "unknown");
      var tone = decision === "proxied" ? "ok" : decision === "blocked" ? "error" : "warn";
      out.className = "banner banner-" + tone;
      out.textContent = "Decision: " + decision.toUpperCase() +
        " | Host: " + (res.host || url) +
        " | " + (res.reason || "Evaluated against current routing policy.");
      out.classList.remove("hidden");
    } catch (err) {
      out.className = "banner banner-error";
      out.textContent = err && err.message ? err.message : "Route test failed.";
      out.classList.remove("hidden");
    }
  }

  async function loadLogs() {
    if (!state.bridge) return;
    var pre = byId("logs-output");
    pre.textContent = "Loading logs...";
    try {
      var res = await state.bridge.callAction("get_logs", { tail: 120 }, state.bridge.config || {});
      var lines = Array.isArray(res.lines) ? res.lines : [];
      pre.textContent = lines.length ? lines.join("\n") : (res.message || "No log lines available.");
    } catch (err) {
      pre.textContent = err && err.message ? err.message : "Could not load logs.";
    }
  }

  function wireEvents() {
    byId("btn-refresh").addEventListener("click", function () { void refresh(); });
    byId("btn-reconnect").addEventListener("click", function () { void reconnect(); });
    byId("btn-pause").addEventListener("click", function () { void emergencyPause(); });
    byId("btn-switch-loc").addEventListener("click", function () { void switchLocation(); });
    byId("btn-test-route").addEventListener("click", function () { void testRoute(); });
    byId("btn-load-logs").addEventListener("click", function () { void loadLogs(); });
    byId("btn-toggle-ip").addEventListener("click", function () {
      state.ipVisible = !state.ipVisible;
      byId("val-exit-ip").classList.toggle("blurred", !state.ipVisible);
      byId("btn-toggle-ip").textContent = state.ipVisible ? "Hide IP" : "Show IP";
    });
  }

  async function boot() {
    wireEvents();
    if (!window.BazarrPluginUI) {
      setBanner("Plugin UI bridge script is unavailable.", "error");
      return;
    }
    try {
      state.bridge = await window.BazarrPluginUI.connect();
      await refresh();
    } catch (err) {
      setBanner(err && err.message ? err.message : "Could not connect to Bazarr+.", "error");
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, { once: true });
  } else {
    void boot();
  }
})();
