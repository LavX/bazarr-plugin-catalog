"use strict";

(function () {
  var SECRET_KEYS = [
    "wireguard_private_key",
    "wireguard_preshared_key",
    "openvpn_user",
    "openvpn_password",
    "openvpn_key",
    "openvpn_cert",
    "openvpn_encrypted_key",
    "openvpn_key_passphrase",
    "openvpn_custom_config",
    "external_proxy_username",
    "external_proxy_password",
    "control_api_key",
  ];

  function stripSecrets(cfg) {
    var clean = {};
    Object.keys(cfg || {}).forEach(function (k) {
      if (SECRET_KEYS.indexOf(k) === -1) {
        clean[k] = cfg[k];
      }
    });
    return clean;
  }

  function clearSecretInputs() {
    [
      "wg-private-key",
      "wg-preshared-key",
      "ovpn-user",
      "ovpn-password",
      "ext-proxy-user",
      "ext-proxy-pass",
      "ext-control-key",
    ].forEach(function (id) {
      var el = byId(id);
      if (el) el.value = "";
    });
  }

  var state = {
    bridge: null,
    step: 1,
    providers: [],
    locations: {},
    pendingSecrets: {},
    config: {},
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function clearNode(node) {
    while (node && node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function showBanner(text, tone) {
    var el = byId("feedback-banner");
    if (!el) return;
    el.className = "banner" + (tone ? " banner-" + tone : "");
    el.textContent = text;
    el.classList.remove("hidden");
  }

  function selectedMode() {
    var checked = document.querySelector('input[name="gluetun-mode"]:checked');
    return checked ? checked.value : "disabled";
  }

  function setMode(mode) {
    var radios = document.querySelectorAll('input[name="gluetun-mode"]');
    radios.forEach(function (r) {
      r.checked = r.value === mode;
      var parent = r.closest(".mode-option");
      if (parent) {
        parent.classList.toggle("selected", r.checked);
      }
    });
    var showCompose = mode === "external_proxy";
    byId("compose-snippet-wrap").classList.toggle("hidden", !showCompose);
    byId("managed-creds-wrap").classList.toggle("hidden", mode !== "managed_service");
    byId("external-creds-wrap").classList.toggle("hidden", mode !== "external_proxy" && mode !== "monitor_only");
  }

  function setStep(num) {
    state.step = num;
    [1, 2, 3].forEach(function (n) {
      byId("step-panel-" + n).classList.toggle("hidden", n !== num);
      byId("step-btn-" + n).classList.toggle("active", n === num);
    });
  }

  function updateProtocolFields() {
    var proto = byId("protocol-select").value;
    byId("wg-fields").classList.toggle("hidden", proto !== "wireguard");
    byId("ovpn-fields").classList.toggle("hidden", proto !== "openvpn");
  }

  function renderProviders(filterText) {
    var select = byId("provider-select");
    var current = select.value || state.config.vpn_service_provider || "mullvad";
    clearNode(select);
    var query = (filterText || "").trim().toLowerCase();
    state.providers.forEach(function (prov) {
      if (query && prov.name.toLowerCase().indexOf(query) === -1 && prov.id.indexOf(query) === -1) {
        return;
      }
      var opt = document.createElement("option");
      opt.value = prov.id;
      opt.textContent = prov.popular ? prov.name + " (Popular)" : prov.name;
      select.appendChild(opt);
    });
    if (select.options.length > 0) {
      select.value = current;
      if (!select.value) {
        select.selectedIndex = 0;
      }
    }
    updateProviderHint();
  }

  function updateProviderHint() {
    var id = byId("provider-select").value;
    var match = state.providers.find(function (p) { return p.id === id; });
    byId("provider-hint").textContent = match && match.hint ? match.hint : "";
    if (match && Array.isArray(match.protocols) && match.protocols.length === 1) {
      byId("protocol-select").value = match.protocols[0];
      updateProtocolFields();
    }
  }

  function renderLocalTargets(targets) {
    var box = byId("local-target-chips");
    clearNode(box);
    if (!Array.isArray(targets) || targets.length === 0) {
      var empty = document.createElement("span");
      empty.className = "chip";
      empty.textContent = "No Arr or Media Server targets detected yet";
      box.appendChild(empty);
      return;
    }
    targets.forEach(function (t) {
      var chip = document.createElement("span");
      chip.className = "chip";
      var label = (t.name || t.kind || "Target") + ": " + t.host + (t.port ? ":" + t.port : "");
      chip.textContent = label;
      box.appendChild(chip);
    });
  }

  function collectDraftConfig() {
    var rulesRaw = byId("custom-bypass").value || "";
    var bypassRules = rulesRaw
      .split(/[\n,]+/)
      .map(function (s) { return s.trim(); })
      .filter(Boolean);

    var next = {
      mode: selectedMode(),
      kill_switch: byId("chk-kill-switch").checked,
      bypass_local_targets: byId("chk-bypass-local").checked,
      route_remote_arr: byId("chk-route-remote-arr").checked,
      bypass_rules: bypassRules,
      vpn_service_provider: byId("provider-select").value || "mullvad",
      vpn_type: byId("protocol-select").value || "wireguard",
      server_countries: byId("server-countries").value.trim(),
      server_cities: byId("server-cities").value.trim(),
      server_regions: byId("server-regions").value.trim(),
      wireguard_addresses: byId("wg-addresses").value.trim(),
      wireguard_public_key: byId("wg-public-key").value.trim(),
      wireguard_endpoint_ip: byId("wg-endpoint-ip").value.trim(),
      wireguard_endpoint_port: byId("wg-endpoint-port").value.trim(),
      wireguard_mtu: byId("wg-mtu").value.trim(),
      external_proxy_url: byId("ext-proxy-url").value.trim(),
      control_url: byId("ext-control-url").value.trim(),
    };

    var secretInputs = {
      wireguard_private_key: byId("wg-private-key").value.trim(),
      wireguard_preshared_key: byId("wg-preshared-key").value.trim(),
      openvpn_user: byId("ovpn-user").value.trim(),
      openvpn_password: byId("ovpn-password").value.trim(),
      external_proxy_username: byId("ext-proxy-user").value.trim(),
      external_proxy_password: byId("ext-proxy-pass").value.trim(),
      control_api_key: byId("ext-control-key").value.trim(),
    };
    Object.keys(state.pendingSecrets).forEach(function (k) {
      if (state.pendingSecrets[k]) {
        next[k] = state.pendingSecrets[k];
      }
    });
    Object.keys(secretInputs).forEach(function (k) {
      if (secretInputs[k]) {
        next[k] = secretInputs[k];
      }
    });
    return next;
  }

  function hydrateFromConfig(cfg) {
    state.config = cfg || {};
    setMode(cfg.mode || "disabled");
    byId("protocol-select").value = cfg.vpn_type || "wireguard";
    updateProtocolFields();
    byId("server-countries").value = cfg.server_countries || "";
    byId("server-cities").value = cfg.server_cities || "";
    byId("server-regions").value = cfg.server_regions || "";
    byId("wg-addresses").value = cfg.wireguard_addresses || "";
    byId("wg-public-key").value = cfg.wireguard_public_key || "";
    byId("wg-endpoint-ip").value = cfg.wireguard_endpoint_ip || "";
    byId("wg-endpoint-port").value = cfg.wireguard_endpoint_port ? String(cfg.wireguard_endpoint_port) : "";
    byId("wg-mtu").value = cfg.wireguard_mtu ? String(cfg.wireguard_mtu) : "";
    byId("ext-proxy-url").value = cfg.external_proxy_url || "";
    byId("ext-control-url").value = cfg.control_url || "";
    byId("chk-kill-switch").checked = cfg.kill_switch !== false;
    byId("chk-bypass-local").checked = cfg.bypass_local_targets !== false;
    byId("chk-route-remote-arr").checked = cfg.route_remote_arr === true;
    byId("custom-bypass").value = Array.isArray(cfg.bypass_rules) ? cfg.bypass_rules.join(", ") : "";
    if (state.providers.length > 0) {
      renderProviders(byId("provider-search").value);
    }
  }

  async function detectModes() {
    if (!state.bridge) return;
    try {
      var res = await state.bridge.callAction("detect_modes", {}, stripSecrets(collectDraftConfig()));
      var caps = res.host_capabilities || {};
      var det = res.detected || {};
      var parts = [];
      parts.push(caps.docker_available ? "Docker available" : "Docker unavailable");
      parts.push(caps.tun_device_available ? "/dev/net/tun ready" : "/dev/net/tun not detected");
      if (det.sibling_proxy_detected) {
        parts.push("Detected sibling gluetun:8888");
        if (!byId("ext-proxy-url").value) {
          byId("ext-proxy-url").value = det.sibling_proxy_url || "http://gluetun:8888";
        }
        if (det.sibling_control_detected && !byId("ext-control-url").value) {
          byId("ext-control-url").value = det.sibling_control_url || "http://gluetun:8000";
        }
      }
      if (det.local_control_detected) {
        parts.push("Detected local Gluetun on 127.0.0.1:8000 (network_mode: service:gluetun)");
      }
      byId("host-cap-summary").textContent = parts.join(" | ");
      renderLocalTargets(res.local_targets || []);
    } catch (err) {
      byId("host-cap-summary").textContent = err && err.message ? err.message : "Could not detect host capabilities.";
    }
  }

  async function loadProviders() {
    if (!state.bridge) return;
    try {
      var res = await state.bridge.callAction("list_providers", {}, {});
      state.providers = res.providers || [];
      state.locations = res.locations || {};
      renderProviders("");
      var dl = byId("country-list");
      clearNode(dl);
      Object.keys(state.locations).sort().forEach(function (country) {
        var opt = document.createElement("option");
        opt.value = country;
        dl.appendChild(opt);
      });
    } catch (err) {
      showBanner(err && err.message ? err.message : "Failed to load provider catalog.", "error");
    }
  }

  async function handleImport(actionName) {
    var content = byId("conf-paste").value;
    if (!content.trim()) {
      showBanner("Paste or drop a configuration file first.", "warn");
      return;
    }
    try {
      var res = await state.bridge.callAction(actionName, { content: content }, stripSecrets(collectDraftConfig()));
      var box = byId("import-summary");
      box.classList.remove("hidden");
      if (actionName === "parse_wireguard") {
        var patch = res.config_patch || {};
        var sec = res.secret_patch || {};
        if (patch.vpn_service_provider) byId("provider-select").value = patch.vpn_service_provider;
        byId("protocol-select").value = "wireguard";
        updateProtocolFields();
        if (patch.wireguard_addresses) byId("wg-addresses").value = patch.wireguard_addresses;
        if (patch.wireguard_public_key) byId("wg-public-key").value = patch.wireguard_public_key;
        if (patch.wireguard_endpoint_ip) byId("wg-endpoint-ip").value = patch.wireguard_endpoint_ip;
        if (patch.wireguard_endpoint_port) byId("wg-endpoint-port").value = String(patch.wireguard_endpoint_port);
        if (patch.wireguard_mtu) byId("wg-mtu").value = String(patch.wireguard_mtu);
        if (sec.wireguard_private_key) state.pendingSecrets.wireguard_private_key = sec.wireguard_private_key;
        if (sec.wireguard_preshared_key) state.pendingSecrets.wireguard_preshared_key = sec.wireguard_preshared_key;
        box.className = "banner banner-ok";
        box.textContent = "Imported WireGuard configuration (address " + (patch.wireguard_addresses || "") + "). Private key staged for encrypted save.";
      } else {
        state.pendingSecrets.openvpn_custom_config = res.sanitized_ovpn || "";
        byId("provider-select").value = "custom";
        byId("protocol-select").value = "openvpn";
        updateProtocolFields();
        var stripped = res.stripped_directives || [];
        box.className = "banner banner-ok";
        box.textContent = "Imported OpenVPN configuration." + (stripped.length ? " Stripped unsafe directives: " + stripped.join(", ") + "." : " Zero unsafe directives found.");
      }
      state.bridge.setDirty(true);
    } catch (err) {
      showBanner(err && err.message ? err.message : "Could not parse configuration file.", "error");
    }
  }

  async function saveOnly() {
    if (!state.bridge) return;
    try {
      await state.bridge.save(collectDraftConfig());
      state.pendingSecrets = {};
      clearSecretInputs();
      state.bridge.setDirty(false);
      showBanner("Gluetun settings saved.", "ok");
    } catch (err) {
      showBanner(err && err.message ? err.message : "Failed to save settings.", "error");
    }
  }

  async function applyAndVerify() {
    if (!state.bridge) return;
    var verifyBox = byId("verify-result");
    verifyBox.className = "banner";
    verifyBox.textContent = "Saving settings, starting Gluetun, and verifying exit IP...";
    verifyBox.classList.remove("hidden");
    try {
      var draft = collectDraftConfig();
      await state.bridge.save(draft);
      state.pendingSecrets = {};
      clearSecretInputs();
      state.bridge.setDirty(false);
      var publicDraft = stripSecrets(draft);
      var res = await state.bridge.callAction("apply_and_verify", {}, publicDraft);
      var testRes = res.test || {};
      var pill = byId("header-status-pill");
      if (res.ok) {
        verifyBox.className = "banner banner-ok";
        verifyBox.textContent = (testRes.message || "Verified.") +
          (testRes.public_ip ? " Exit IP: " + testRes.public_ip : "") +
          (testRes.country ? " (" + testRes.country + ")" : "");
        pill.className = "status-pill ok";
        pill.textContent = "Connected";
      } else {
        verifyBox.className = "banner banner-error";
        verifyBox.textContent = testRes.message || "Verification failed.";
        pill.className = "status-pill fail";
        pill.textContent = "Attention";
      }
    } catch (err) {
      verifyBox.className = "banner banner-error";
      verifyBox.textContent = err && err.message ? err.message : "Failed to apply Gluetun route.";
    }
  }

  function wireEvents() {
    [1, 2, 3].forEach(function (n) {
      byId("step-btn-" + n).addEventListener("click", function () { setStep(n); });
    });
    byId("btn-next-1").addEventListener("click", function () { setStep(2); });
    byId("btn-back-2").addEventListener("click", function () { setStep(1); });
    byId("btn-next-2").addEventListener("click", function () { setStep(3); });
    byId("btn-back-3").addEventListener("click", function () { setStep(2); });
    byId("btn-detect").addEventListener("click", function () { void detectModes(); });
    byId("btn-parse-wg").addEventListener("click", function () { void handleImport("parse_wireguard"); });
    byId("btn-parse-ovpn").addEventListener("click", function () { void handleImport("parse_openvpn"); });
    byId("btn-save-only").addEventListener("click", function () { void saveOnly(); });
    byId("btn-apply-verify").addEventListener("click", function () { void applyAndVerify(); });

    document.querySelectorAll('input[name="gluetun-mode"]').forEach(function (r) {
      r.addEventListener("change", function () {
        setMode(selectedMode());
        if (state.bridge) state.bridge.setDirty(true);
      });
    });

    byId("provider-search").addEventListener("input", function (e) {
      renderProviders(e.target.value);
    });
    byId("provider-select").addEventListener("change", function () {
      updateProviderHint();
      if (state.bridge) state.bridge.setDirty(true);
    });
    byId("protocol-select").addEventListener("change", function () {
      updateProtocolFields();
      if (state.bridge) state.bridge.setDirty(true);
    });

    var dz = byId("conf-dropzone");
    dz.addEventListener("dragover", function (e) {
      e.preventDefault();
      dz.classList.add("dragover");
    });
    dz.addEventListener("dragleave", function () {
      dz.classList.remove("dragover");
    });
    dz.addEventListener("drop", function (e) {
      e.preventDefault();
      dz.classList.remove("dragover");
      var file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (!file) return;
      var reader = new FileReader();
      reader.onload = function () {
        byId("conf-paste").value = String(reader.result || "");
        var lower = (file.name || "").toLowerCase();
        if (lower.endsWith(".ovpn")) {
          void handleImport("parse_openvpn");
        } else {
          void handleImport("parse_wireguard");
        }
      };
      reader.readAsText(file);
    });
  }

  async function boot() {
    wireEvents();
    if (!window.BazarrPluginUI) {
      showBanner("Plugin UI bridge script is unavailable.", "error");
      return;
    }
    try {
      state.bridge = await window.BazarrPluginUI.connect();
      hydrateFromConfig(state.bridge.config || {});
      state.bridge.onUpdate(function (next) {
        if (next && next.config) {
          hydrateFromConfig(next.config);
        }
      });
      await loadProviders();
      await detectModes();
      var pill = byId("header-status-pill");
      pill.textContent = (state.config.mode && state.config.mode !== "disabled") ? "Configured" : "Not Enabled";
    } catch (err) {
      showBanner(err && err.message ? err.message : "Could not connect to Bazarr+.", "error");
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, { once: true });
  } else {
    void boot();
  }
})();
