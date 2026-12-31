"use strict";

(function () {
  var state = {
    initialized: false,
    bridge: null,
    pluginId: "context_memory",
    mediaType: "",
    mediaEntity: "",
    mediaId: 0,
    arrInstanceId: null,
    title: "",
    data: null,
    models: [],
    activeTab: "entities",
    editing: null,
    selectedScope: 0,
    scopeAutoInitialized: false,
    customScopes: [],
    domainDefaultsSet: false,
    langDefaultsSet: false,
    userPickedSourceSubKey: "",
    translateBusy: false,
    pollGeneration: 0,
    presets: [],
    selectedPresetId: "",
  };

  function el(id) {
    return document.getElementById(id);
  }

  function make(tag, className, text) {
    var node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function formatBytes(bytes) {
    var num = Number(bytes || 0);
    if (num >= 1024 * 1024) {
      return (num / (1024 * 1024)).toFixed(1) + " MB";
    }
    if (num >= 1024) {
      return (num / 1024).toFixed(1) + " KB";
    }
    return num + " B";
  }

  function plural(count, singular, pluralWord) {
    var n = Number(count || 0);
    return n + " " + (n === 1 ? singular : pluralWord);
  }

  function parseCssColorRgb(raw) {
    if (!raw || typeof raw !== "string") return null;
    var s = raw.trim();
    var hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(s);
    if (hex) {
      var h = hex[1];
      if (h.length === 3) {
        return [
          parseInt(h[0] + h[0], 16),
          parseInt(h[1] + h[1], 16),
          parseInt(h[2] + h[2], 16),
        ];
      }
      return [
        parseInt(h.slice(0, 2), 16),
        parseInt(h.slice(2, 4), 16),
        parseInt(h.slice(4, 6), 16),
      ];
    }
    var rgb = /^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/i.exec(s);
    if (rgb) {
      return [Number(rgb[1]), Number(rgb[2]), Number(rgb[3])];
    }
    return null;
  }

  function relativeLuminance(rgb) {
    var channels = rgb.map(function (c) {
      var v = Math.max(0, Math.min(255, c)) / 255;
      return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
  }

  function syncAccentContrast() {
    var computed = getComputedStyle(document.documentElement);
    var accentVal = computed.getPropertyValue("--accent") || "";
    var rgb = parseCssColorRgb(accentVal);
    if (!rgb) return;
    var lum = relativeLuminance(rgb);
    var darkRatio = (lum + 0.05) / 0.055;
    var whiteRatio = 1.05 / (lum + 0.05);
    var ink = darkRatio >= whiteRatio ? "#11131a" : "#ffffff";
    document.documentElement.style.setProperty("--accent-text", ink);
    document.documentElement.style.setProperty("--accent-fg", ink);
  }

  function isSportsLeagueTarget() {
    var m = (state.data && state.data.media) || {};
    var mt = String(state.mediaType || m.media_type || "").toLowerCase();
    var ent = String(state.mediaEntity || m.entity || "").toLowerCase();
    var sk = String(m.source_kind || "").toLowerCase();
    return (mt === "sports" && ent === "league") || (mt === "source" && sk === "league");
  }

  function isSportsEventTarget() {
    var m = (state.data && state.data.media) || {};
    var mt = String(state.mediaType || m.media_type || "").toLowerCase();
    var ent = String(state.mediaEntity || m.entity || "").toLowerCase();
    var sk = String(m.source_kind || "").toLowerCase();
    return mt === "sports_event" || (mt === "sports" && ent !== "league") || (mt === "source" && sk === "sports_event");
  }

  function isSeriesOrEpisodeTarget() {
    var m = (state.data && state.data.media) || {};
    var mt = String(state.mediaType || m.media_type || "").toLowerCase();
    var sk = String(m.source_kind || "").toLowerCase();
    return mt === "series" || mt === "episode" || mt === "source_group" || (mt === "source" && (sk === "show" || sk === "episode"));
  }

  function isContainerTarget() {
    var m = (state.data && state.data.media) || {};
    var mt = String(state.mediaType || m.media_type || "").toLowerCase();
    var ent = String(state.mediaEntity || m.entity || "").toLowerCase();
    return isSportsLeagueTarget() || mt === "series" || (mt === "source" && ent === "group");
  }

  function supportsScopeBar() {
    return isSportsLeagueTarget() || isSportsEventTarget() || isSeriesOrEpisodeTarget();
  }

  function formatScopePill(seasonVal) {
    var n = Number(seasonVal || 0);
    if (!n || n <= 0) return "";
    if (isSportsLeagueTarget() || isSportsEventTarget() || n >= 1900) {
      return String(n);
    }
    return "S" + String(n);
  }

  function matchesSelectedScope(itemSeason) {
    var sel = Number(state.selectedScope || 0);
    if (!sel || sel <= 0) return true;
    var s = Number(itemSeason || 0);
    if (!s || s <= 0) return true;
    if (isSportsLeagueTarget() || isSportsEventTarget()) {
      return s === sel;
    }
    return s <= sel;
  }

  function friendlyMediaKind(kind) {
    var m = (state.data && state.data.media) || {};
    var sk = String(m.source_kind || "").toLowerCase();
    var low = String(kind || "").toLowerCase();
    if (low === "source") {
      if (sk === "movie") return "Movie";
      if (sk === "league") return "Sports League";
      if (sk === "sports_event") return "Sports Event";
      if (sk === "show") return "Series";
      if (sk === "episode") return "Episode";
      return "Local library";
    }
    if (low === "movie") return "Movie";
    if (low === "series") return "Series";
    if (low === "episode") return "Episode";
    if (low === "sports") return isSportsLeagueTarget() ? "Sports League" : "Sports Event";
    if (low === "sports_event") return "Sports Event";
    return low ? low.charAt(0).toUpperCase() + low.slice(1) : "";
  }

  function applyTheme(theme) {
    if (theme && typeof theme === "object") {
      if (theme.colorScheme === "light" || theme.colorScheme === "dark") {
        document.documentElement.setAttribute("data-color-scheme", theme.colorScheme);
      }
      if (theme.vars && typeof theme.vars === "object") {
        var keys = Object.keys(theme.vars);
        for (var i = 0; i < keys.length; i++) {
          var k = keys[i];
          var v = theme.vars[k];
          if (k.indexOf("--") === 0 && typeof v === "string" && v.length <= 128) {
            document.documentElement.style.setProperty(k, v);
          }
        }
      }
    }
    syncAccentContrast();
  }

  function showFeedback(message, level) {
    var banner = el("feedback-banner");
    var text = el("feedback-text");
    banner.className = "alert";
    if (level === "error") {
      banner.classList.add("alert-danger");
    } else if (level === "warning") {
      banner.classList.add("alert-warning");
    } else {
      banner.classList.add("alert-success");
    }
    text.textContent = message;
  }

  function hideFeedback() {
    el("feedback-banner").classList.add("hidden");
  }

  function callRpc(action, payload) {
    if (!state.bridge || typeof state.bridge.callPanelAction !== "function") {
      return Promise.reject(new Error("Host UI bridge is not connected."));
    }
    return state.bridge.callPanelAction(action, payload || {});
  }

  function switchTab(tabName) {
    state.activeTab = tabName;
    var tabs = ["entities", "inbox", "translate", "actions"];
    for (var i = 0; i < tabs.length; i++) {
      var name = tabs[i];
      var btn = el("tab-btn-" + name);
      var panel = el("panel-" + name);
      var active = name === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
      panel.classList.toggle("hidden", !active);
    }
  }

  function titleCaseToken(raw) {
    var s = String(raw || "").trim();
    if (!s) return "";
    return s.replace(/_/g, " ").replace(/\b([a-z])/g, function (_m, c) { return c.toUpperCase(); });
  }

  function formatSourceKind(raw) {
    var k = String(raw || "").trim().toLowerCase();
    var map = {
      wikimedia_cast: "Wikipedia",
      wikimedia: "Wikipedia",
      wikidata: "Wikidata",
      wikipedia_glossary: "Wikipedia Glossary",
      ai_glossary_suggest: "AI Suggest",
      season_prescan: "Pre-Scan",
      cross_episode: "Cross-Episode",
      tmdb: "TMDB",
      thesportsdb: "TheSportsDB",
      anilist: "AniList",
      user: "Manual",
      human_sub: "Human Sub",
      metadata: "Metadata",
    };
    return map[k] || titleCaseToken(k);
  }

  function formatEntityType(raw) {
    var k = String(raw || "").trim().toLowerCase();
    var map = {
      person: "Person",
      athlete: "Athlete",
      team: "Team",
      venue: "Venue",
      jargon: "Jargon",
      place: "Place",
      org: "Organization",
      faction: "Faction",
      item: "Item",
      idiom: "Idiom",
      other: "Other",
    };
    return map[k] || titleCaseToken(k);
  }

  function formatGender(raw) {
    var k = String(raw || "").trim().toLowerCase();
    if (k === "non_binary") return "Non-binary";
    return titleCaseToken(k);
  }

  function formatTrustTier(raw) {
    var k = String(raw || "").trim().toLowerCase();
    var map = {
      pinned: "Pinned",
      metadata: "Verified",
      human_sub: "Verified",
      external_structured: "Verified",
      promoted: "Verified",
      candidate: "Candidate",
      banned: "Banned",
    };
    return map[k] || titleCaseToken(k);
  }

  function makeBadge(label, variant) {
    var cls = "badge" + (variant ? " badge-" + variant : "");
    return make("span", cls, label);
  }

  function makeButton(label, cls, onClick) {
    var btn = make("button", "btn btn-sm " + cls, label);
    btn.type = "button";
    btn.addEventListener("click", onClick);
    return btn;
  }

  function renderScopeBar() {
    var bar = el("scope-bar");
    var lbl = el("scope-bar-label");
    var sel = el("scope-select");
    var hint = el("scope-hint");
    if (!bar || !sel) return;

    var show = supportsScopeBar();
    bar.classList.toggle("hidden", !show);
    if (!show) {
      state.selectedScope = 0;
      var hideWraps = document.querySelectorAll(".scope-field-wrap");
      for (var hw = 0; hw < hideWraps.length; hw++) hideWraps[hw].classList.add("hidden");
      return;
    }

    var data = state.data || {};
    var isSportsAny = isSportsLeagueTarget() || isSportsEventTarget();
    var activeSeason = Number(data.active_season || 0);
    if (!state.scopeAutoInitialized && activeSeason > 0) {
      state.selectedScope = activeSeason;
      state.scopeAutoInitialized = true;
    } else if (!state.scopeAutoInitialized) {
      state.scopeAutoInitialized = true;
    }

    lbl.textContent = isSportsAny ? "Year" : "Scope";
    var rawAvail = Array.isArray(data.available_seasons) ? data.available_seasons : [];
    var rawHost = Array.isArray(data.host_seasons) ? data.host_seasons : [];
    var seen = {};
    var opts = [];
    function pushOpt(v) {
      var n = Number(v || 0);
      if (n > 0 && !seen[n]) {
        seen[n] = true;
        opts.push(n);
      }
    }
    for (var h = 0; h < rawHost.length; h++) pushOpt(rawHost[h]);
    for (var i = 0; i < rawAvail.length; i++) pushOpt(rawAvail[i]);
    for (var j = 0; j < state.customScopes.length; j++) pushOpt(state.customScopes[j]);
    if (state.selectedScope > 0) pushOpt(state.selectedScope);
    if (isSportsAny) {
      opts.sort(function (a, b) { return b - a; });
    } else {
      opts.sort(function (a, b) { return a - b; });
    }

    clearNode(sel);
    var allOpt = make("option", "", isSportsAny ? "All years" : "All seasons");
    allOpt.value = "0";
    sel.appendChild(allOpt);
    for (var k = 0; k < opts.length; k++) {
      var val = opts[k];
      var o = make("option", "", isSportsAny ? String(val) : "Season " + String(val));
      o.value = String(val);
      sel.appendChild(o);
    }
    var customOpt = make("option", "", isSportsAny ? "Custom year..." : "Custom season...");
    customOpt.value = "__custom__";
    sel.appendChild(customOpt);
    sel.value = String(state.selectedScope || 0);

    var customIn = el("scope-custom-input");
    if (customIn) {
      customIn.placeholder = isSportsAny ? "e.g. 2026" : "e.g. 3";
      customIn.min = isSportsAny ? "1900" : "1";
      customIn.max = isSportsAny ? "2100" : "99";
    }
    // Sync explicit scope inputs on Add forms (so user can override to 0 = permanent at any time).
    var scopeWraps = document.querySelectorAll(".scope-field-wrap");
    for (var sw = 0; sw < scopeWraps.length; sw++) {
      scopeWraps[sw].classList.toggle("hidden", !show);
    }
    var scopeLabels = document.querySelectorAll(".scope-field-label");
    for (var sl = 0; sl < scopeLabels.length; sl++) {
      scopeLabels[sl].textContent = isSportsAny ? "Year (0=All)" : "Season (0=All)";
    }
    var scopeInputs = ["ent-season", "gl-season", "reg-season", "fact-season"];
    for (var si = 0; si < scopeInputs.length; si++) {
      var inp = el(scopeInputs[si]);
      if (inp && document.activeElement !== inp) {
        inp.value = String(state.selectedScope || 0);
      }
    }
    if (hint) {
      if (state.selectedScope > 0) {
        hint.textContent = isSportsAny
          ? "Permanent + " + state.selectedScope + " roster (also sent to Enrich)"
          : (state.selectedScope === 1 ? "Permanent + S1" : "Permanent + S1 to S" + state.selectedScope);
      } else {
        hint.textContent = isSportsAny
          ? "Showing all years"
          : "Showing all seasons";
      }
    }
  }

  function applyDomainCopyAndDefaults(isSportsAny) {
    var data = state.data || {};
    var entTitle = el("entities-section-title");
    if (entTitle) entTitle.textContent = isSportsAny ? "Teams, Athletes, and Venues" : "Characters and Entities";
    var entRole = el("ent-role");
    if (entRole) entRole.placeholder = isSportsAny ? "Driver, Coach, Club, Circuit" : "Lead, Captain, Mentor";
    var glSrc = el("gl-source");
    if (glSrc) glSrc.placeholder = isSportsAny ? "e.g. undercut, Parc Fermé" : "e.g. the One";
    var regSec = el("registers-section");
    if (regSec) regSec.classList.toggle("hidden", isSportsAny);
    var factTitle = el("facts-section-title");
    if (factTitle) factTitle.textContent = isSportsAny ? "Sports Rules and Notes" : "Lore Fact Cards";
    var factLbl = el("fact-season-label");
    if (factLbl) factLbl.textContent = isSportsAny ? "Year (0=All)" : "Season (0=All)";
    var factSum = el("fact-summary");
    if (factSum) {
      factSum.placeholder = isSportsAny
        ? "Concise rule, roster note, or circuit detail"
        : "Concise diegetic lore fact";
    }
    var cuesArea = el("tr-custom-cues");
    if (cuesArea) {
      cuesArea.placeholder = isSportsAny
        ? "One cue per line, e.g. Max Verstappen dives inside Charles Leclerc at Sainte Dévote."
        : "One cue per line, e.g. Paul Atreides walked across Arrakis.";
    }
    if (!state.domainDefaultsSet) {
      if (el("ent-type")) el("ent-type").value = isSportsAny ? "athlete" : "person";
      if (el("fact-cat")) el("fact-cat").value = isSportsAny ? "sports_rule" : "lore";
      state.domainDefaultsSet = true;
    }
    if (!state.langDefaultsSet && data.default_target_lang) {
      var defTgt = String(data.default_target_lang || "en");
      var defSrc = String(data.default_source_lang || "en");
      if (el("gl-src-lang")) el("gl-src-lang").value = defSrc;
      if (el("gl-tgt-lang")) el("gl-tgt-lang").value = defTgt;
      if (el("reg-lang")) el("reg-lang").value = defTgt;
      if (el("tr-target-lang")) el("tr-target-lang").value = defTgt;
      if (el("enrich-lang")) el("enrich-lang").value = defTgt;
      if (el("suggest-src-lang")) el("suggest-src-lang").value = defSrc;
      if (el("suggest-tgt-lang")) el("suggest-tgt-lang").value = defTgt;
      state.langDefaultsSet = true;
    }
  }

  async function refreshEntries() {
    try {
      var data = await callRpc("entries", {});
      state.data = data;
      try {
        var pres = await callRpc("presets", { include_entries: true });
        state.presets = (pres && pres.presets) || [];
      } catch (_presetErr) {
        state.presets = (data && data.available_presets) || [];
      }
      renderAll();
    } catch (err) {
      showFeedback("Failed to load Context Memory: " + (err.message || String(err)), "error");
    }
  }

  function renderHeader() {
    var data = state.data || {};
    var media = data.media || {};
    var stats = data.stats || {};
    var storage = data.storage || {};
    var titleText = data.title || state.title || media.title || data.title_key || "Context Memory";
    el("media-title").textContent = titleText;

    var metaParts = [];
    var yearVal = media.year || data.year;
    if (yearVal) {
      metaParts.push(String(yearVal));
    }
    if (data.sport) {
      metaParts.push(String(data.sport));
    }
    var seasonNum = Number(media.season != null ? media.season : (media.season_number != null ? media.season_number : (data.active_season || 0)));
    var episodeNum = Number(media.episode != null ? media.episode : (media.episode_number != null ? media.episode_number : 0));
    if (seasonNum > 0 && episodeNum > 0) {
      var sPad = seasonNum < 10 ? "0" + seasonNum : String(seasonNum);
      var ePad = episodeNum < 10 ? "0" + episodeNum : String(episodeNum);
      metaParts.push("S" + sPad + "E" + ePad);
    } else {
      var kindLabel = friendlyMediaKind(state.mediaType || media.media_type);
      if (kindLabel) {
        metaParts.push(kindLabel);
      }
    }
    var metaNode = el("media-meta");
    metaNode.textContent = metaParts.join(", ") || "Per-title memory store";
    if (data.title_key) {
      metaNode.title = "Key: " + data.title_key;
    }

    var isLeague = isSportsLeagueTarget();
    var isSportEv = isSportsEventTarget();
    var showLegacyLeagueForm = isLeague && !Boolean(data.host_title_resolved);
    var sportsBar = el("sports-league-bar");
    var leagueMetaForm = el("sports-league-meta-form");
    var eventLinkForm = el("sports-event-link-form");
    if (sportsBar && leagueMetaForm && eventLinkForm) {
      sportsBar.classList.toggle("hidden", !showLegacyLeagueForm && !isSportEv);
      leagueMetaForm.classList.toggle("hidden", !showLegacyLeagueForm);
      eventLinkForm.classList.toggle("hidden", !isSportEv);
      if (showLegacyLeagueForm) {
        if (document.activeElement !== el("sports-league-name")) {
          el("sports-league-name").value = data.title || media.title || "";
        }
        if (document.activeElement !== el("sports-league-sport")) {
          el("sports-league-sport").value = data.sport || "";
        }
      }
      if (isSportEv) {
        var lSel = el("sports-league-select");
        clearNode(lSel);
        var noneOpt = make("option", "", "None (event only)");
        noneOpt.value = "";
        lSel.appendChild(noneOpt);
        var availLeagues = Array.isArray(data.available_leagues) ? data.available_leagues : [];
        for (var li = 0; li < availLeagues.length; li++) {
          var lg = availLeagues[li];
          var lgLabel = lg.title || lg.title_key;
          if (lg.sport) lgLabel += " (" + lg.sport + ")";
          var lgOpt = make("option", "", lgLabel);
          lgOpt.value = lg.title_key;
          lSel.appendChild(lgOpt);
        }
        lSel.value = data.parent_title_key || "";
      }
    }
    var isSportsAny = isLeague || isSportEv;
    var tmdbWrap = el("src-tmdb-wrap");
    var tmdbInput = el("src-tmdb");
    var tmdbHint = el("src-tmdb-hint");
    var tsdbWrap = el("src-thesportsdb-wrap");
    var anilistWrap = el("src-anilist-wrap");
    var anilistIdWrap = el("enrich-anilist-id-wrap");
    if (tmdbWrap && tmdbInput) {
      tmdbWrap.classList.toggle("hidden", isSportsAny);
      var tmdbReady = Boolean(data.tmdb_configured);
      tmdbInput.disabled = !tmdbReady;
      if (!tmdbReady) tmdbInput.checked = false;
      tmdbWrap.classList.toggle("is-disabled", !tmdbReady);
      if (tmdbHint) tmdbHint.classList.toggle("hidden", tmdbReady || isSportsAny);
    }
    if (tsdbWrap) {
      tsdbWrap.classList.toggle("hidden", !isSportsAny);
    }
    if (anilistWrap) {
      anilistWrap.classList.toggle("hidden", isSportsAny);
    }
    if (anilistIdWrap) {
      anilistIdWrap.classList.toggle("hidden", isSportsAny);
    }
    if (isSportsAny && el("src-thesportsdb") && !state.sourcesPrefSet) {
      el("src-thesportsdb").checked = true;
      if (el("src-anilist")) el("src-anilist").checked = false;
      if (tmdbInput) tmdbInput.checked = false;
      state.sourcesPrefSet = true;
    } else if (!isSportsAny && el("src-thesportsdb") && !state.sourcesPrefSet) {
      el("src-thesportsdb").checked = false;
      state.sourcesPrefSet = true;
    }

    // Compute tab count badges from the currently filtered scope so badges always match visible items.
    renderScopeBar();
    applyDomainCopyAndDefaults(isSportsAny);

    var filteredEntCount = ((data.entities || []).filter(function (it) { return matchesSelectedScope(it.season); })).length;
    var filteredGlCount = ((data.glossary || []).filter(function (it) { return matchesSelectedScope(it.season); })).length;
    var filteredRegCount = isSportsAny
      ? 0
      : ((data.registers || []).filter(function (it) { return matchesSelectedScope(it.season); })).length;
    var filteredFcCount = ((data.fact_cards || []).filter(function (it) { return matchesSelectedScope(it.season || it.season_from); })).length;
    var totalStored = filteredEntCount + filteredGlCount + filteredRegCount + filteredFcCount;
    var entitiesBadge = el("entities-badge");
    if (entitiesBadge) {
      entitiesBadge.textContent = String(totalStored);
      entitiesBadge.classList.toggle("hidden", totalStored === 0);
    }

    var pending = ((data.review_inbox || []).filter(function (it) {
      var p = it.payload || {};
      return matchesSelectedScope(p.season || p.season_from);
    })).length;
    var inboxBadge = el("inbox-badge");
    inboxBadge.textContent = String(pending);
    inboxBadge.classList.toggle("hidden", pending === 0);

    var dbBytes = Number(storage.db_bytes !== undefined ? storage.db_bytes : stats.db_bytes || 0);
    var hardCap = Number(storage.hard_cap_bytes || stats.hard_cap_bytes || 67108864);
    var warnBytes = Number(storage.warn_bytes || 41943040);
    var limitBytes = Number(storage.limit_bytes || 52428800);
    var pct = hardCap > 0 ? Math.min(100, Math.round((dbBytes / hardCap) * 100)) : 0;

    el("storage-text").textContent = formatBytes(dbBytes) + " / " + formatBytes(hardCap);
    var fill = el("storage-fill");
    fill.style.width = pct + "%";
    fill.className = "storage-fill";
    if (dbBytes >= limitBytes) {
      fill.classList.add("danger");
    } else if (dbBytes >= warnBytes) {
      fill.classList.add("warn");
    }
    el("storage-progressbar").setAttribute("aria-valuenow", String(pct));

    var drift = data.drift || {};
    var driftBanner = el("drift-banner");
    if (drift.detected) {
      el("drift-reason").textContent = drift.reason || "External ID changed since memory was bound.";
      driftBanner.classList.remove("hidden");
    } else {
      driftBanner.classList.add("hidden");
    }

    var isSeries = isSeriesOrEpisodeTarget();
    el("prescan-section").classList.toggle("hidden", !isSeries);

    if (isSeries) {
      var select = el("prescan-season");
      var currentVal = select.value;
      clearNode(select);
      var allOpt = make("option", "", "All seasons");
      allOpt.value = "0";
      select.appendChild(allOpt);
      var seasons = Array.isArray(data.host_seasons) && data.host_seasons.length
        ? data.host_seasons
        : (Array.isArray(data.available_seasons) ? data.available_seasons : []);
      for (var s = 0; s < seasons.length; s++) {
        var opt = make("option", "", "Season " + seasons[s]);
        opt.value = String(seasons[s]);
        select.appendChild(opt);
      }
      if (currentVal) {
        select.value = currentVal;
      }
    }

    var sourcesAvail = Boolean(data.sources_available);
    el("sources-unavailable-note").classList.toggle("hidden", sourcesAvail);
    el("sources-controls").classList.toggle("hidden", !sourcesAvail);
  }

  function renderEditForm(itemType, item) {
    var box = make("div", "edit-row");
    var showScope = supportsScopeBar();
    var isSportsAny = isSportsLeagueTarget() || isSportsEventTarget();
    function makeSeasonInput(val) {
      var inp = make("input", "");
      inp.type = "number";
      inp.min = "0";
      inp.max = "2100";
      inp.style.width = "74px";
      inp.value = String(Number(val || 0));
      inp.placeholder = isSportsAny ? "Year (0=All)" : "Season (0=All)";
      inp.title = isSportsAny ? "Year (0 = All years)" : "Season (0 = All seasons)";
      return inp;
    }
    if (itemType === "entity") {
      var nameIn = make("input", "");
      nameIn.type = "text";
      nameIn.value = item.name || "";
      nameIn.maxLength = 60;
      var typeSel = make("select", "");
      var types = ["person", "athlete", "team", "venue", "jargon", "place", "org", "faction", "item", "idiom", "other"];
      for (var t = 0; t < types.length; t++) {
        var to = make("option", "", types[t]);
        to.value = types[t];
        if ((item.entity_type || "person") === types[t]) to.selected = true;
        typeSel.appendChild(to);
      }
      var roleIn = make("input", "");
      roleIn.type = "text";
      roleIn.value = item.role || "";
      roleIn.maxLength = 120;
      roleIn.placeholder = "Role";
      var gSel = make("select", "");
      var genders = ["", "male", "female", "non_binary"];
      for (var i = 0; i < genders.length; i++) {
        var o = make("option", "", genders[i] || "Unspecified");
        o.value = genders[i];
        if ((item.gender || "") === genders[i]) {
          o.selected = true;
        }
        gSel.appendChild(o);
      }
      var entSeasonIn = showScope ? makeSeasonInput(item.season) : null;
      box.appendChild(nameIn);
      box.appendChild(typeSel);
      box.appendChild(gSel);
      box.appendChild(roleIn);
      if (entSeasonIn) box.appendChild(entSeasonIn);
      box.appendChild(
        makeButton("Save", "btn-primary", function () {
          var payload = {
            name: nameIn.value,
            entity_type: typeSel.value,
            gender: gSel.value,
            role: roleIn.value,
          };
          if (entSeasonIn) payload.season = parseInt(entSeasonIn.value || "0", 10) || 0;
          runReview("edit", "entity", item.id, payload);
        })
      );
    } else if (itemType === "entity_alias") {
      var aliasFormIn = make("input", "");
      aliasFormIn.type = "text";
      aliasFormIn.value = item.surface_form || "";
      aliasFormIn.maxLength = 60;
      aliasFormIn.placeholder = "Alias form";
      var aliasLangIn = make("input", "");
      aliasLangIn.type = "text";
      aliasLangIn.value = item.lang || "";
      aliasLangIn.maxLength = 16;
      aliasLangIn.placeholder = "Lang (optional)";
      box.appendChild(aliasFormIn);
      box.appendChild(aliasLangIn);
      box.appendChild(
        makeButton("Save", "btn-primary", function () {
          runReview("edit", "entity_alias", item.id, {
            surface_form: aliasFormIn.value,
            lang: aliasLangIn.value,
          });
        })
      );
    } else if (itemType === "glossary") {
      var tgtIn = make("input", "");
      tgtIn.type = "text";
      tgtIn.value = item.target_term || "";
      tgtIn.maxLength = 60;
      tgtIn.placeholder = "Target term";
      var noteIn = make("input", "");
      noteIn.type = "text";
      noteIn.value = item.note || "";
      noteIn.maxLength = 120;
      noteIn.placeholder = "Note";
      var glSeasonIn = showScope ? makeSeasonInput(item.season) : null;
      var dntLbl = make("label", "checkbox-label");
      var dntBox = make("input", "");
      dntBox.type = "checkbox";
      dntBox.checked = Boolean(item.dnt);
      dntLbl.appendChild(dntBox);
      dntLbl.appendChild(make("span", "", "DNT"));
      box.appendChild(tgtIn);
      box.appendChild(noteIn);
      if (glSeasonIn) box.appendChild(glSeasonIn);
      box.appendChild(dntLbl);
      box.appendChild(
        makeButton("Save", "btn-primary", function () {
          var payload = {
            target_term: tgtIn.value,
            note: noteIn.value,
            dnt: dntBox.checked,
          };
          if (glSeasonIn) payload.season = parseInt(glSeasonIn.value || "0", 10) || 0;
          runReview("edit", "glossary", item.id, payload);
        })
      );
    } else if (itemType === "register") {
      var regSel = make("select", "");
      var regs = ["informal", "formal", "honorific"];
      for (var r = 0; r < regs.length; r++) {
        var ro = make("option", "", regs[r]);
        ro.value = regs[r];
        if ((item.register || "") === regs[r]) {
          ro.selected = true;
        }
        regSel.appendChild(ro);
      }
      var rNote = make("input", "");
      rNote.type = "text";
      rNote.value = item.note || "";
      rNote.placeholder = "Note";
      var regSeasonIn = showScope ? makeSeasonInput(item.season) : null;
      box.appendChild(regSel);
      box.appendChild(rNote);
      if (regSeasonIn) box.appendChild(regSeasonIn);
      box.appendChild(
        makeButton("Save", "btn-primary", function () {
          var payload = {
            register: regSel.value,
            note: rNote.value,
          };
          if (regSeasonIn) payload.season = parseInt(regSeasonIn.value || "0", 10) || 0;
          runReview("edit", "register", item.id, payload);
        })
      );
    } else if (itemType === "fact_card") {
      var catSel = make("select", "");
      var cats = ["lore", "roster", "sports_rule", "faction", "location", "rule", "arc", "style"];
      for (var c = 0; c < cats.length; c++) {
        var co = make("option", "", cats[c]);
        co.value = cats[c];
        if ((item.category || "lore") === cats[c]) co.selected = true;
        catSel.appendChild(co);
      }
      var fcSeasonIn = showScope ? makeSeasonInput(item.season || item.season_from) : null;
      var sumIn = make("input", "");
      sumIn.type = "text";
      sumIn.value = item.summary || "";
      sumIn.maxLength = 180;
      sumIn.style.flex = "1";
      box.appendChild(catSel);
      if (fcSeasonIn) box.appendChild(fcSeasonIn);
      box.appendChild(sumIn);
      box.appendChild(
        makeButton("Save", "btn-primary", function () {
          var payload = {
            category: catSel.value,
            summary: sumIn.value,
            subject_entities: item.subject_entities || [],
          };
          if (fcSeasonIn) payload.season_from = parseInt(fcSeasonIn.value || "0", 10) || 0;
          runReview("edit", "fact_card", item.id, payload);
        })
      );
    }
    box.appendChild(
      makeButton("Cancel", "btn-secondary", function () {
        state.editing = null;
        renderAll();
      })
    );
    return box;
  }

  function isEditing(itemType, itemId) {
    return state.editing && state.editing.type === itemType && state.editing.id === itemId;
  }

  function renderEntities() {
    var container = el("entities-list");
    clearNode(container);
    var allItems = (state.data && state.data.entities) || [];
    var items = allItems.filter(function (it) { return matchesSelectedScope(it.season); });
    el("count-entities").textContent = items.length + " items";
    if (!items.length) {
      container.appendChild(make("div", "list-empty", "No entities stored for this title yet."));
      return;
    }
    for (var i = 0; i < items.length; i++) {
      (function (item) {
        var row = make("div", "list-row");
        if (isEditing("entity", item.id)) {
          row.appendChild(renderEditForm("entity", item));
          container.appendChild(row);
          return;
        }
        var main = make("div", "row-main");
        main.appendChild(make("div", "row-primary", item.name));
        var details = [];
        if (item.entity_type) details.push(formatEntityType(item.entity_type));
        if (item.gender) details.push(formatGender(item.gender));
        if (item.role) details.push(item.role);
        if (item.aliases && item.aliases.length > 1) {
          var aliasNames = [];
          var isEntCandidate = item.trust_tier === "candidate";
          for (var a = 0; a < item.aliases.length; a++) {
            var al = item.aliases[a];
            if (al.trust_tier === "banned") continue;
            if (!isEntCandidate && al.trust_tier === "candidate") continue;
            var sf = al.surface_form;
            if (sf && sf !== item.name) aliasNames.push(sf);
          }
          if (aliasNames.length) {
            details.push("Aliases: " + aliasNames.slice(0, 4).join(", "));
          }
        }
        if (details.length) {
          main.appendChild(make("div", "row-secondary", details.join(", ")));
        }
        var badges = make("div", "badge-row");
        if (item.inherited) {
          if (item.inherited_kind === "preset") {
            var presetBadge = makeBadge("Preset", "inherited");
            if (item.preset_name) presetBadge.title = "Preset: " + item.preset_name;
            badges.appendChild(presetBadge);
          } else {
            badges.appendChild(makeBadge("League", "inherited"));
          }
        }
        var entScope = formatScopePill(item.season);
        if (entScope) badges.appendChild(makeBadge(entScope, "scope"));
        badges.appendChild(makeBadge(formatTrustTier(item.trust_tier), item.trust_tier));
        if (item.provenance && item.provenance.source_kind) {
          badges.appendChild(makeBadge(formatSourceKind(item.provenance.source_kind), ""));
        }
        main.appendChild(badges);

        var actions = make("div", "row-actions");
        if (!item.inherited) {
          if (item.trust_tier !== "pinned") {
            actions.appendChild(makeButton("Pin", "btn-secondary", function () { runReview("pin", "entity", item.id); }));
          }
          actions.appendChild(makeButton("Edit", "btn-secondary", function () { state.editing = { type: "entity", id: item.id }; renderAll(); }));
          if (item.trust_tier !== "banned") {
            actions.appendChild(makeButton("Ban", "btn-secondary", function () { runReview("ban", "entity", item.id); }));
          } else {
            actions.appendChild(makeButton("Unban", "btn-secondary", function () { runReview("unban", "entity", item.id); }));
          }
          actions.appendChild(makeButton("Delete", "btn-secondary", function () { runReview("delete", "entity", item.id); }));
        }

        row.appendChild(main);
        row.appendChild(actions);
        container.appendChild(row);
      })(items[i]);
    }
  }

  function renderGlossary() {
    var container = el("glossary-list");
    clearNode(container);
    var allItems = (state.data && state.data.glossary) || [];
    var items = allItems.filter(function (it) { return matchesSelectedScope(it.season); });
    el("count-glossary").textContent = items.length + " items";
    if (!items.length) {
      container.appendChild(make("div", "list-empty", "No glossary rules stored yet."));
      return;
    }
    for (var i = 0; i < items.length; i++) {
      (function (item) {
        var row = make("div", "list-row");
        if (isEditing("glossary", item.id)) {
          row.appendChild(renderEditForm("glossary", item));
          container.appendChild(row);
          return;
        }
        var main = make("div", "row-main");
        var targetLabel = item.dnt ? item.source_term + " (do not translate)" : (item.target_term || "(unset)");
        main.appendChild(make("div", "row-primary", item.source_term + " -> " + targetLabel));
        var sub = [];
        sub.push((item.source_lang || "any") + " -> " + item.target_lang);
        if (item.note) sub.push(item.note);
        main.appendChild(make("div", "row-secondary", sub.join(", ")));

        var badges = make("div", "badge-row");
        if (item.inherited) {
          if (item.inherited_kind === "preset") {
            var presetBadge = makeBadge("Preset", "inherited");
            if (item.preset_name) presetBadge.title = "Preset: " + item.preset_name;
            badges.appendChild(presetBadge);
          } else {
            badges.appendChild(makeBadge("League", "inherited"));
          }
        }
        var glScope = formatScopePill(item.season);
        if (glScope) badges.appendChild(makeBadge(glScope, "scope"));
        badges.appendChild(makeBadge(formatTrustTier(item.trust_tier), item.trust_tier));
        if (item.dnt) badges.appendChild(makeBadge("DNT", ""));
        if (item.provenance && item.provenance.source_kind) badges.appendChild(makeBadge(formatSourceKind(item.provenance.source_kind), ""));
        main.appendChild(badges);

        var actions = make("div", "row-actions");
        if (!item.inherited) {
          if (item.trust_tier !== "pinned") {
            actions.appendChild(makeButton("Pin", "btn-secondary", function () { runReview("pin", "glossary", item.id); }));
          }
          actions.appendChild(makeButton("Edit", "btn-secondary", function () { state.editing = { type: "glossary", id: item.id }; renderAll(); }));
          if (item.trust_tier !== "banned") {
            actions.appendChild(makeButton("Ban", "btn-secondary", function () { runReview("ban", "glossary", item.id); }));
          }
          actions.appendChild(makeButton("Delete", "btn-secondary", function () { runReview("delete", "glossary", item.id); }));
        }

        row.appendChild(main);
        row.appendChild(actions);
        container.appendChild(row);
      })(items[i]);
    }
  }

  function renderRegisters() {
    var container = el("registers-list");
    clearNode(container);
    var allItems = (state.data && state.data.registers) || [];
    var items = allItems.filter(function (it) { return matchesSelectedScope(it.season); });
    el("count-registers").textContent = items.length + " items";
    if (!items.length) {
      container.appendChild(make("div", "list-empty", "No pairwise address register rules stored yet."));
      return;
    }
    for (var i = 0; i < items.length; i++) {
      (function (item) {
        var row = make("div", "list-row");
        if (isEditing("register", item.id)) {
          row.appendChild(renderEditForm("register", item));
          container.appendChild(row);
          return;
        }
        var main = make("div", "row-main");
        main.appendChild(make("div", "row-primary", item.from_entity + " -> " + item.to_entity + ": " + item.register));
        var sub = [item.target_lang];
        if (item.note) sub.push(item.note);
        main.appendChild(make("div", "row-secondary", sub.join(", ")));

        var badges = make("div", "badge-row");
        if (item.inherited) {
          if (item.inherited_kind === "preset") {
            var presetBadge = makeBadge("Preset", "inherited");
            if (item.preset_name) presetBadge.title = "Preset: " + item.preset_name;
            badges.appendChild(presetBadge);
          } else {
            badges.appendChild(makeBadge("League", "inherited"));
          }
        }
        var regScope = formatScopePill(item.season);
        if (regScope) badges.appendChild(makeBadge(regScope, "scope"));
        badges.appendChild(makeBadge(formatTrustTier(item.trust_tier), item.trust_tier));
        main.appendChild(badges);

        var actions = make("div", "row-actions");
        if (!item.inherited) {
          if (item.trust_tier !== "pinned") {
            actions.appendChild(makeButton("Pin", "btn-secondary", function () { runReview("pin", "register", item.id); }));
          }
          actions.appendChild(makeButton("Edit", "btn-secondary", function () { state.editing = { type: "register", id: item.id }; renderAll(); }));
          actions.appendChild(makeButton("Ban", "btn-secondary", function () { runReview("ban", "register", item.id); }));
          actions.appendChild(makeButton("Delete", "btn-secondary", function () { runReview("delete", "register", item.id); }));
        }

        row.appendChild(main);
        row.appendChild(actions);
        container.appendChild(row);
      })(items[i]);
    }
  }

  function renderFactCards() {
    var container = el("facts-list");
    clearNode(container);
    var allItems = (state.data && state.data.fact_cards) || [];
    var items = allItems.filter(function (it) { return matchesSelectedScope(it.season || it.season_from); });
    el("count-facts").textContent = items.length + " items";
    if (!items.length) {
      container.appendChild(make("div", "list-empty", "No lore Fact Cards stored yet."));
      return;
    }
    for (var i = 0; i < items.length; i++) {
      (function (item) {
        var row = make("div", "list-row");
        if (isEditing("fact_card", item.id)) {
          row.appendChild(renderEditForm("fact_card", item));
          container.appendChild(row);
          return;
        }
        var main = make("div", "row-main");
        main.appendChild(make("div", "row-primary", item.summary));
        var badges = make("div", "badge-row");
        if (item.inherited) {
          if (item.inherited_kind === "preset") {
            var presetBadge = makeBadge("Preset", "inherited");
            if (item.preset_name) presetBadge.title = "Preset: " + item.preset_name;
            badges.appendChild(presetBadge);
          } else {
            badges.appendChild(makeBadge("League", "inherited"));
          }
        }
        var fcScope = formatScopePill(item.season || item.season_from);
        if (fcScope) badges.appendChild(makeBadge(fcScope, "scope"));
        badges.appendChild(makeBadge(formatTrustTier(item.trust_tier), item.trust_tier));
        badges.appendChild(makeBadge(titleCaseToken(item.category), ""));
        if (item.provenance && item.provenance.source_kind) {
          badges.appendChild(makeBadge(formatSourceKind(item.provenance.source_kind), ""));
        }
        main.appendChild(badges);

        var actions = make("div", "row-actions");
        if (!item.inherited) {
          if (item.trust_tier !== "pinned") {
            actions.appendChild(makeButton("Pin", "btn-secondary", function () { runReview("pin", "fact_card", item.id); }));
          }
          actions.appendChild(makeButton("Edit", "btn-secondary", function () { state.editing = { type: "fact_card", id: item.id }; renderAll(); }));
          actions.appendChild(makeButton("Ban", "btn-secondary", function () { runReview("ban", "fact_card", item.id); }));
          actions.appendChild(makeButton("Delete", "btn-secondary", function () { runReview("delete", "fact_card", item.id); }));
        }

        row.appendChild(main);
        row.appendChild(actions);
        container.appendChild(row);
      })(items[i]);
    }
  }

  function renderInbox() {
    var container = el("inbox-list");
    clearNode(container);
    var allItems = (state.data && state.data.review_inbox) || [];
    var items = allItems.filter(function (it) {
      var p = it.payload || {};
      return matchesSelectedScope(p.season || p.season_from);
    });
    items.sort(function (a, b) {
      var aEps = Number(a.episode_count || ((a.payload && Array.isArray(a.payload.distinct_episodes)) ? a.payload.distinct_episodes.length : 0));
      var bEps = Number(b.episode_count || ((b.payload && Array.isArray(b.payload.distinct_episodes)) ? b.payload.distinct_episodes.length : 0));
      if (bEps !== aEps) return bEps - aEps;
      return String(a.summary || "").localeCompare(String(b.summary || ""));
    });
    el("count-inbox").textContent = items.length + " pending";
    if (!items.length) {
      container.appendChild(make("div", "list-empty", "No pending candidates in Review Inbox."));
      return;
    }
    for (var i = 0; i < items.length; i++) {
      (function (item) {
        var row = make("div", "list-row");
        var inboxPayload = item.payload || {};
        if (isEditing("inbox_" + item.item_type, item.id)) {
          row.appendChild(renderEditForm(item.item_type, inboxPayload));
          container.appendChild(row);
          return;
        }
        var main = make("div", "row-main");
        main.appendChild(make("div", "row-primary", item.summary));
        if (inboxPayload.note) {
          main.appendChild(make("div", "row-secondary", inboxPayload.note));
        }
        var badges = make("div", "badge-row");
        var inboxScope = formatScopePill(inboxPayload.season || inboxPayload.season_from);
        if (inboxScope) badges.appendChild(makeBadge(inboxScope, "scope"));
        var epCount = Number(item.episode_count || (Array.isArray(inboxPayload.distinct_episodes) ? inboxPayload.distinct_episodes.length : 0));
        if (epCount >= 2) {
          badges.appendChild(makeBadge("Seen in " + epCount + " episodes", "scope"));
        }
        badges.appendChild(makeBadge(titleCaseToken(item.item_type), ""));
        if (inboxPayload.dnt || inboxPayload.do_not_translate) {
          badges.appendChild(makeBadge("DNT", "dnt"));
        }
        var prov = item.provenance || {};
        if (prov.origin) badges.appendChild(makeBadge(titleCaseToken(prov.origin), ""));
        if (prov.source_kind) badges.appendChild(makeBadge(formatSourceKind(prov.source_kind), ""));
        if (prov.model_id) badges.appendChild(makeBadge(prov.model_id, ""));
        if (prov.stale) badges.appendChild(makeBadge("Stale", "stale"));
        main.appendChild(badges);

        var actions = make("div", "row-actions");
        actions.appendChild(
          makeButton("Approve", "btn-primary", function () {
            runReview("approve", item.item_type, item.id);
          })
        );
        actions.appendChild(
          makeButton("Edit", "btn-secondary", function () {
            state.editing = { type: "inbox_" + item.item_type, id: item.id };
            renderAll();
          })
        );
        actions.appendChild(
          makeButton("Pin", "btn-secondary", function () {
            runReview("pin", item.item_type, item.id);
          })
        );
        actions.appendChild(
          makeButton("Ban", "btn-secondary", function () {
            runReview("ban", item.item_type, item.id);
          })
        );
        row.appendChild(main);
        row.appendChild(actions);
        container.appendChild(row);
      })(items[i]);
    }
  }

  function renderTranslatePanel() {
    var data = state.data || {};
    var conns = Array.isArray(data.ai_connections) ? data.ai_connections : [];
    var subs = Array.isArray(data.subtitles) ? data.subtitles : [];
    var aiAvail = Boolean(data.ai_available && conns.length > 0);

    var isLeague = isSportsLeagueTarget();
    var isContainer = isContainerTarget();
    var leagueNote = el("tr-league-note");
    if (leagueNote) {
      leagueNote.classList.toggle("hidden", !isContainer);
      var noteTitle = el("tr-container-note-title");
      var noteText = el("tr-container-note-text");
      if (noteTitle && noteText) {
        if (isLeague) {
          noteTitle.textContent = "League memory scope";
          noteText.textContent = "Subtitle translation runs on individual sports event rows. You can preview this league's Context Pack below using optional sample cues.";
        } else {
          noteTitle.textContent = "Series memory scope";
          noteText.textContent = "Subtitle translation runs on individual episode rows. You can preview this series's Context Pack below using optional sample cues.";
        }
      }
    }
    el("tr-no-ai-banner").classList.toggle("hidden", aiAvail || isContainer);
    el("tr-ai-status").textContent = isContainer
      ? (isLeague ? "Preview only (league)" : "Preview only (series)")
      : aiAvail
        ? conns.length + (conns.length === 1 ? " AI connection" : " AI connections")
        : "No AI connection";
    syncTranslateButtonState();

    var subSel = el("tr-source-sub");
    clearNode(subSel);
    if (subs.length === 0) {
      var noneOpt = make("option", "", "No external subtitle indexed");
      noneOpt.value = "";
      subSel.appendChild(noneOpt);
    } else {
      for (var i = 0; i < subs.length; i++) {
        var s = subs[i];
        var label = String(s.language || "unknown").toUpperCase();
        if (s.hi) label += " (HI)";
        if (s.forced) label += " (Forced)";
        if (s.format) label += " [" + s.format + "]";
        var opt = make("option", "", label);
        opt.value = String(i);
        subSel.appendChild(opt);
      }
      syncSourceSubSelection();
    }

    var connSel = el("tr-connection");
    var prevConn = connSel.value;
    clearNode(connSel);
    if (!aiAvail) {
      var noConnOpt = make("option", "", "No AI connections available");
      noConnOpt.value = "";
      connSel.appendChild(noConnOpt);
      connSel.disabled = true;
    } else {
      connSel.disabled = false;
      var defOpt = make("option", "", "Host default AI connection");
      defOpt.value = "";
      connSel.appendChild(defOpt);
      for (var j = 0; j < conns.length; j++) {
        var c = conns[j];
        var cLabel = c.label || c.model || c.id;
        var cOpt = make("option", "", cLabel);
        cOpt.value = String(c.id || "");
        connSel.appendChild(cOpt);
      }
      if (prevConn) {
        connSel.value = prevConn;
      }
    }

    var modelSel = el("tr-model");
    var prevModel = modelSel.value;
    clearNode(modelSel);
    if (!aiAvail) {
      var noModelOpt = make("option", "", "No AI connections available");
      noModelOpt.value = "";
      modelSel.appendChild(noModelOpt);
      modelSel.disabled = true;
    } else {
      modelSel.disabled = false;
      var defM = make("option", "", "Connection default");
      defM.value = "";
      modelSel.appendChild(defM);
      for (var m = 0; m < state.models.length; m++) {
        var mOpt = make("option", "", state.models[m]);
        mOpt.value = state.models[m];
        modelSel.appendChild(mOpt);
      }
      if (prevModel) {
        modelSel.value = prevModel;
      }
    }
    var sugConnSel = el("suggest-connection");
    var sugBtn = el("btn-suggest-glossary");
    var sugHint = el("suggest-no-ai-hint");
    if (sugConnSel) {
      var prevSugConn = sugConnSel.value;
      clearNode(sugConnSel);
      if (!aiAvail) {
        var noSugOpt = make("option", "", "No AI connections available");
        noSugOpt.value = "";
        sugConnSel.appendChild(noSugOpt);
        sugConnSel.disabled = true;
      } else {
        sugConnSel.disabled = false;
        var defSugOpt = make("option", "", "Host default AI connection");
        defSugOpt.value = "";
        sugConnSel.appendChild(defSugOpt);
        for (var sc = 0; sc < conns.length; sc++) {
          var sConn = conns[sc];
          var scOpt = make("option", "", sConn.label || sConn.model || sConn.id);
          scOpt.value = String(sConn.id || "");
          sugConnSel.appendChild(scOpt);
        }
        if (prevSugConn) sugConnSel.value = prevSugConn;
      }
    }
    if (sugBtn) sugBtn.disabled = !aiAvail;
    if (sugHint) sugHint.classList.toggle("hidden", aiAvail);
  }

  var ISO3_TO_2 = {
    eng: "en", hun: "hu", fra: "fr", fre: "fr", deu: "de", ger: "de",
    spa: "es", ita: "it", por: "pt", rus: "ru", jpn: "ja", kor: "ko",
    zho: "zh", chi: "zh", pol: "pl", nld: "nl", dut: "nl", ces: "cs",
    cze: "cs", slk: "sk", slo: "sk", ron: "ro", rum: "ro", tur: "tr",
    ara: "ar", ukr: "uk", swe: "sv", nor: "no", dan: "da", fin: "fi",
    ell: "el", gre: "el", heb: "he", hin: "hi", vie: "vi", tha: "th",
    ind: "id", hrv: "hr", srp: "sr", bul: "bg", cat: "ca",
  };

  function normalizeBaseLang(code) {
    var raw = String(code || "").trim().toLowerCase().replace(/_/g, "-");
    if (!raw) return "";
    var base = raw.split("-")[0];
    return ISO3_TO_2[base] || base;
  }

  function subKey(s) {
    if (!s) return "";
    return [
      s.path || "",
      s.id !== undefined && s.id !== null ? String(s.id) : "",
      normalizeBaseLang(s.language || ""),
      s.hi ? "1" : "0",
      s.forced ? "1" : "0",
      s.format || "",
    ].join("|");
  }

  function syncTranslateButtonState() {
    var btn = el("btn-tr-run");
    if (!btn) return;
    var data = state.data || {};
    var conns = Array.isArray(data.ai_connections) ? data.ai_connections : [];
    var aiAvail = Boolean(data.ai_available && conns.length > 0);
    btn.disabled = Boolean(state.translateBusy) || !aiAvail || isContainerTarget();
  }

  function syncSourceSubSelection() {
    var subSel = el("tr-source-sub");
    if (!subSel) return;
    var data = state.data || {};
    var subs = Array.isArray(data.subtitles) ? data.subtitles : [];
    if (!subs.length) return;
    if (state.userPickedSourceSubKey) {
      for (var i = 0; i < subs.length; i++) {
        if (subKey(subs[i]) === state.userPickedSourceSubKey) {
          subSel.value = String(i);
          return;
        }
      }
      state.userPickedSourceSubKey = "";
    }
    var tgtLangBase = normalizeBaseLang(el("tr-target-lang") ? el("tr-target-lang").value : "");
    var mediaOrigLang = normalizeBaseLang(
      (data.media && (data.media.original_language || data.media.source_lang)) || ""
    );
    subSel.value = String(pickDefaultSourceSubIndex(subs, tgtLangBase, mediaOrigLang));
  }

  function pickDefaultSourceSubIndex(subs, targetLangBase, mediaOrigLang) {
    if (!Array.isArray(subs) || !subs.length) return 0;
    var bestIdx = 0;
    var bestScore = -1000;
    for (var i = 0; i < subs.length; i++) {
      var s = subs[i] || {};
      var lang = normalizeBaseLang(s.language || "");
      var score = 0;
      if (targetLangBase && lang && lang !== targetLangBase) {
        score += 100;
      } else if (targetLangBase && lang === targetLangBase) {
        score -= 100;
      }
      if (mediaOrigLang && lang === mediaOrigLang) {
        score += 30;
      } else if (lang === "en") {
        score += 20;
      }
      if (!s.hi) score += 5;
      if (!s.forced) score += 5;
      if (score > bestScore) {
        bestScore = score;
        bestIdx = i;
      }
    }
    return bestIdx;
  }

  function setTranslateProgress(visible, text, pct) {
    state.translateBusy = Boolean(visible);
    var box = el("tr-job-status");
    if (box) {
      box.classList.toggle("hidden", !visible);
      if (visible) {
        var clamped = Math.max(5, Math.min(100, Math.round(Number(pct) || 0)));
        el("tr-job-text").textContent = text || "Translating...";
        el("tr-job-pct").textContent = clamped + "%";
        el("tr-job-fill").style.width = clamped + "%";
      }
    }
    syncTranslateButtonState();
  }

  function showTranslateOutcome(res, fallbackTargetLang) {
    if (!res || res.ok === false) {
      showFeedback("Translation failed: " + ((res && res.error) || "unknown error"), "error");
      return;
    }
    var msg =
      "Translated " + (res.cue_count || 0) + " cues into " + (res.target_lang || fallbackTargetLang || "") +
      (res.model ? " via " + res.model : "") +
      (res.written ? " (saved to disk)." : " (preview only).");
    if (res.extraction && res.extraction.added) {
      var ex = res.extraction.added;
      var totalEx = (ex.entities || 0) + (ex.glossary || 0) + (ex.registers || 0) + (ex.fact_cards || 0);
      if (totalEx > 0) {
        msg += " Quarantined " + totalEx + " new candidate(s) in Review Inbox.";
      }
    }
    hideFeedback();
    el("tr-result-text").textContent = msg;
    el("tr-result-box").classList.remove("hidden");
    if (state.bridge && typeof state.bridge.toast === "function") {
      state.bridge.toast(msg, "success", "Context Memory");
    }
  }

  async function pollTranslateJob(jobId, runId, fallbackTargetLang) {
    var gen = state.pollGeneration;
    setTranslateProgress(true, "Translating (Job #" + jobId + "): queued...", 5);
    var attempts = 0;
    var consecutiveErrors = 0;
    while (attempts < 1200) {
      if (state.pollGeneration !== gen) {
        setTranslateProgress(false);
        return;
      }
      attempts += 1;
      await new Promise(function (resolve) { setTimeout(resolve, 1000); });
      if (state.pollGeneration !== gen) {
        setTranslateProgress(false);
        return;
      }
      var st = null;
      try {
        st = await callRpc("job_status", { job_id: jobId, run_id: runId });
        consecutiveErrors = 0;
      } catch (_pollErr) {
        consecutiveErrors += 1;
        if (consecutiveErrors >= 5) {
          setTranslateProgress(false);
          showFeedback("Lost connection while polling translation job #" + jobId + ". Check the Jobs drawer.", "warning");
          return;
        }
        continue;
      }
      var prog = st && st.progress;
      var pct = 10;
      if (typeof prog === "number") {
        pct = prog <= 1 ? Math.round(prog * 100) : Math.round(prog);
      } else if (prog && typeof prog.fraction === "number") {
        pct = Math.round(prog.fraction * 100);
      } else if (st && st.status === "running") {
        pct = Math.min(90, 15 + Math.floor(attempts / 3) * 5);
      }
      var label = "Translating (Job #" + jobId + "): " + ((st && st.message) || (st && st.status) || "running");
      setTranslateProgress(true, label, pct);
      if (st && st.terminal) {
        setTranslateProgress(false);
        var stLow = String(st.status || "").toLowerCase();
        if (stLow === "cancelled" || stLow === "canceled") {
          showFeedback("Translation job #" + jobId + " was cancelled.", "warning");
        } else if (st.result) {
          showTranslateOutcome(st.result, fallbackTargetLang);
        } else if (st.error) {
          showFeedback("Translation job #" + jobId + " failed: " + st.error, "error");
        } else {
          showFeedback("Translation job #" + jobId + " finished with no summary.", "warning");
        }
        await refreshEntries();
        return;
      }
    }
    setTranslateProgress(false);
    showFeedback("Translation job #" + jobId + " is still running in the Jobs drawer.", "warning");
  }

  async function loadModelsForConnection(connectionId) {
    if (!connectionId) {
      state.models = [];
      renderTranslatePanel();
      return;
    }
    try {
      var res = await callRpc("connections", { connection_id: connectionId });
      state.models = Array.isArray(res && res.models) ? res.models : [];
      renderTranslatePanel();
    } catch (_err) {
      state.models = [];
      renderTranslatePanel();
    }
  }

  function buildTranslatePayload(dryRun) {
    var data = state.data || {};
    var subs = Array.isArray(data.subtitles) ? data.subtitles : [];
    var subIdx = el("tr-source-sub").value;
    var targetLang = el("tr-target-lang").value.trim();
    var payload = {
      target_lang: targetLang || "en",
      dry_run: Boolean(dryRun),
      write: !dryRun,
      extract_candidates: !dryRun && el("tr-extract").checked,
    };
    if (state.selectedScope > 0) {
      payload.season = state.selectedScope;
    }
    var connId = el("tr-connection").value;
    if (connId) {
      payload.connection_id = connId;
    }
    var model = el("tr-model").value;
    if (model) {
      payload.model_override = model;
    }
    var customText = el("tr-custom-cues").value.trim();
    if (customText) {
      payload.source_cues = customText.split(/\r?\n/).filter(function (l) {
        return l.trim().length > 0;
      });
    } else if (subIdx !== "" && subs[Number(subIdx)]) {
      payload.subtitle_ref = subs[Number(subIdx)];
      if (subs[Number(subIdx)].language) {
        payload.source_lang = subs[Number(subIdx)].language;
      }
    }
    return payload;
  }

  function renderPresets() {
    var attachedContainer = el("attached-presets-list");
    var attachSelect = el("preset-attach-select");
    var manageWrap = el("preset-manager-wrap");
    var manageSelect = el("preset-manage-select");
    var entryEditor = el("preset-entry-editor");
    var entriesContainer = el("preset-entries-list");
    var countNode = el("count-presets");
    if (!attachedContainer || !attachSelect || !manageWrap || !manageSelect) return;

    var attached = (state.data && state.data.attached_presets) || [];
    var allPresets = state.presets || (state.data && state.data.available_presets) || [];
    if (countNode) {
      countNode.textContent = attached.length + " attached";
    }

    clearNode(attachedContainer);
    if (!attached.length) {
      attachedContainer.appendChild(make("div", "list-empty", "No glossary presets attached to this title."));
    } else {
      for (var i = 0; i < attached.length; i++) {
        (function (p) {
          var row = make("div", "list-row");
          var main = make("div", "row-main");
          main.appendChild(make("div", "row-primary", p.name));
          var subBits = [
            "Priority " + (p.priority !== undefined ? p.priority : 0),
            "Target: " + (p.target_lang || "*"),
            plural(p.entries_count || 0, "term", "terms"),
          ];
          if (p.description) subBits.push(p.description);
          main.appendChild(make("div", "row-secondary", subBits.join(", ")));
          var actions = make("div", "row-actions");
          actions.appendChild(makeButton("Edit", "btn-secondary", function () {
            state.selectedPresetId = p.preset_id;
            renderPresets();
          }));
          actions.appendChild(makeButton("Detach", "btn-secondary", async function () {
            try {
              await callRpc("detach_preset", { preset_id: p.preset_id });
              showFeedback("Detached preset: " + p.name, "success");
              await refreshEntries();
            } catch (err) {
              showFeedback("Detach failed: " + (err.message || String(err)), "error");
            }
          }));
          row.appendChild(main);
          row.appendChild(actions);
          attachedContainer.appendChild(row);
        })(attached[i]);
      }
    }

    var attachedIds = {};
    for (var a = 0; a < attached.length; a++) attachedIds[attached[a].preset_id] = true;
    var prevAttach = attachSelect.value;
    clearNode(attachSelect);
    var defaultAttachOpt = document.createElement("option");
    defaultAttachOpt.value = "";
    defaultAttachOpt.textContent = allPresets.length ? "Select a preset" : "Create a preset below first";
    attachSelect.appendChild(defaultAttachOpt);
    for (var j = 0; j < allPresets.length; j++) {
      var opt = document.createElement("option");
      opt.value = allPresets[j].preset_id;
      opt.textContent =
        allPresets[j].name +
        " (" + (allPresets[j].entries_count || 0) + " terms, " + (allPresets[j].target_lang || "*") + ")" +
        (attachedIds[allPresets[j].preset_id] ? " [attached]" : "");
      attachSelect.appendChild(opt);
    }
    if (prevAttach) attachSelect.value = prevAttach;

    if (!allPresets.length) {
      manageWrap.classList.add("hidden");
      return;
    }
    manageWrap.classList.remove("hidden");

    var selectedStillExists = false;
    clearNode(manageSelect);
    var defaultManageOpt = document.createElement("option");
    defaultManageOpt.value = "";
    defaultManageOpt.textContent = "Select preset to edit";
    manageSelect.appendChild(defaultManageOpt);
    for (var m = 0; m < allPresets.length; m++) {
      var mOpt = document.createElement("option");
      mOpt.value = allPresets[m].preset_id;
      mOpt.textContent = allPresets[m].name + " (" + (allPresets[m].entries_count || 0) + " terms)";
      manageSelect.appendChild(mOpt);
      if (allPresets[m].preset_id === state.selectedPresetId) {
        selectedStillExists = true;
      }
    }
    if (!selectedStillExists) {
      state.selectedPresetId = allPresets[0].preset_id;
    }
    manageSelect.value = state.selectedPresetId;

    var activePreset = null;
    for (var k = 0; k < allPresets.length; k++) {
      if (allPresets[k].preset_id === state.selectedPresetId) {
        activePreset = allPresets[k];
        break;
      }
    }
    if (!activePreset) {
      entryEditor.classList.add("hidden");
      return;
    }
    entryEditor.classList.remove("hidden");
    var peTlang = el("pe-tlang");
    if (peTlang && !peTlang.dataset.touched) {
      peTlang.value = activePreset.target_lang || "*";
    }
    clearNode(entriesContainer);
    var pEntries = activePreset.entries || [];
    if (!pEntries.length) {
      entriesContainer.appendChild(make("div", "list-empty", "No terms in this preset yet."));
      return;
    }
    for (var e = 0; e < pEntries.length; e++) {
      (function (entry) {
        var row = make("div", "list-row");
        var main = make("div", "row-main");
        var targetLabel = entry.dnt ? entry.source_term + " (do not translate)" : (entry.target_term || "(unset)");
        main.appendChild(make("div", "row-primary", entry.source_term + " -> " + targetLabel));
        var sub = [(entry.source_lang || "any") + " -> " + (entry.target_lang || "*")];
        if (entry.note) sub.push(entry.note);
        main.appendChild(make("div", "row-secondary", sub.join(", ")));
        var actions = make("div", "row-actions");
        actions.appendChild(makeButton("Delete", "btn-secondary", async function () {
          try {
            await callRpc("delete_preset_entry", {
              preset_id: activePreset.preset_id,
              entry_id: entry.entry_id,
            });
            await refreshEntries();
          } catch (err) {
            showFeedback("Delete term failed: " + (err.message || String(err)), "error");
          }
        }));
        row.appendChild(main);
        row.appendChild(actions);
        entriesContainer.appendChild(row);
      })(pEntries[e]);
    }
  }

  function renderAll() {
    renderHeader();
    renderEntities();
    renderGlossary();
    renderRegisters();
    renderFactCards();
    renderInbox();
    renderTranslatePanel();
    renderPresets();
  }

  async function runReview(action, itemType, itemId, fields) {
    try {
      var res = await callRpc("review", {
        action: action,
        item_type: itemType,
        item_id: itemId,
        fields: fields || {},
      });
      if (res && res.ok === false) {
        var rejReason = (res.error || (res.updated && res.updated.error)) || "invalid input";
        showFeedback("Action rejected: " + rejReason, "error");
        return;
      }
      state.editing = null;
      await refreshEntries();
    } catch (err) {
      showFeedback("Review failed: " + (err.message || String(err)), "error");
    }
  }

  async function resolveDrift(resolution) {
    try {
      await callRpc("review", {
        action: "resolve_drift",
        drift_resolution: resolution,
      });
      showFeedback(resolution === "reset" ? "Title memory reset." : "Title memory rebound.", "success");
      await refreshEntries();
    } catch (err) {
      showFeedback("Drift resolution failed: " + (err.message || String(err)), "error");
    }
  }

  function renderFuzzyCandidates(candidates) {
    var wrap = el("fuzzy-candidates-wrap");
    var list = el("fuzzy-candidates-list");
    clearNode(list);
    if (!candidates || !candidates.length) {
      wrap.classList.add("hidden");
      return;
    }
    wrap.classList.remove("hidden");
    for (var i = 0; i < candidates.length; i++) {
      (function (cand) {
        var row = make("div", "list-row");
        var main = make("div", "row-main");
        var isWikidata = cand.source === "wikidata" || (cand.external_id && !cand.anilist_id);
        var label;
        var meta = [];
        var actions = make("div", "row-actions");
        if (isWikidata) {
          var qid = String(cand.external_id || "").trim();
          label = cand.title || qid;
          if (cand.description) meta.push(String(cand.description));
          if (qid) meta.push("Wikidata " + qid);
          actions.appendChild(
            makeButton("Use " + (qid || "match"), "btn-primary", function () {
              wrap.classList.add("hidden");
              runEnrich({ wikidataQid: qid, confirmFuzzy: true });
            })
          );
        } else {
          label = cand.title_english || cand.title_romaji || cand.title_native || ("ID " + cand.anilist_id);
          meta = [cand.format || "", cand.year ? String(cand.year) : "", cand.episodes ? cand.episodes + " eps" : ""].filter(Boolean);
          actions.appendChild(
            makeButton("Use ID " + cand.anilist_id, "btn-primary", function () {
              el("enrich-anilist-id").value = String(cand.anilist_id);
              wrap.classList.add("hidden");
              runEnrich({ anilistId: cand.anilist_id, confirmFuzzy: true });
            })
          );
        }
        main.appendChild(make("div", "row-primary", label));
        if (meta.length) {
          main.appendChild(make("div", "row-secondary", meta.join(", ")));
        }
        row.appendChild(main);
        row.appendChild(actions);
        list.appendChild(row);
      })(candidates[i]);
    }
  }

  function formatEnrichWarning(code) {
    if (code === "sports_missing_league_title") {
      return "Set a League name above before enriching.";
    }
    if (code === "sports_event_missing_league_title") {
      return "Link this event to a parent league with a title before enriching.";
    }
    if (code === "thesportsdb_current_roster_only") {
      return "TheSportsDB only provides current-year rosters; teams were tagged with the current year.";
    }
    if (code === "tmdb_api_key_missing") {
      return "TMDB is disabled or missing an API key in External Context Sources settings.";
    }
    if (code === "context_sources_unavailable") {
      return "External Context Sources plugin is not enabled.";
    }
    if (code === "wikidata_no_exact_id_match" || code === "wikidata_sports_not_found") {
      return "Wikidata found no matching entry for this title.";
    }
    if (code === "thesportsdb_not_found") {
      return "TheSportsDB found no teams for this league name.";
    }
    if (code === "anilist_no_match") {
      return "AniList found no matching anime for this title.";
    }
    if (
      code === "glossary_page_not_found" ||
      code === "glossary_not_found" ||
      code === "glossary_parse_empty" ||
      code === "glossary_page_empty"
    ) {
      return "No matching Wikipedia glossary page was found for this title or sport.";
    }
    if (code === "glossary_missing_title" || code === "glossary_missing_query") {
      return "Set a title or sport name before looking up Wikipedia glossaries.";
    }
    return String(code || "");
  }

  function setEnrichProgress(visible, text, pct) {
    var box = el("enrich-job-status");
    var btn = el("btn-enrich");
    if (!box) return;
    box.classList.toggle("hidden", !visible);
    if (btn) btn.disabled = Boolean(visible);
    if (visible) {
      var clamped = Math.max(5, Math.min(100, Math.round(Number(pct) || 0)));
      el("enrich-job-text").textContent = text || "Enriching...";
      el("enrich-job-pct").textContent = clamped + "%";
      el("enrich-job-fill").style.width = clamped + "%";
    }
  }

  function showEnrichOutcome(res) {
    if (res && Array.isArray(res.fuzzy_candidates) && res.fuzzy_candidates.length) {
      renderFuzzyCandidates(res.fuzzy_candidates);
      showFeedback("Confirm a match below to continue.", "warning");
      return;
    }
    renderFuzzyCandidates([]);
    var added = (res && (res.added || res.ingested)) || {};
    var dedup = (res && res.deduplicated) || {};
    var addedE = Number(added.entities || 0);
    var addedG = Number(added.glossary || 0);
    var addedF = Number(added.fact_cards || 0);
    var totalAdded = addedE + addedG + addedF;
    var totalDedup =
      Number(dedup.entities || 0) +
      Number(dedup.glossary || 0) +
      Number(dedup.fact_cards || 0);

    var perSourceParts = [];
    var ps = (res && res.per_source) || {};
    var psKeys = Object.keys(ps);
    for (var i = 0; i < psKeys.length; i++) {
      var k = psKeys[i];
      var s = ps[k] || {};
      var hits = Number(s.entities || 0) + Number(s.glossary || 0) + Number(s.fact_cards || 0);
      perSourceParts.push(k + ": " + hits);
    }
    var srcSuffix = perSourceParts.length ? " (" + perSourceParts.join(", ") + ")" : "";
    var rawWarns = Array.isArray(res && res.warnings) ? res.warnings : [];
    var warnMsgs = rawWarns
      .filter(function (w) { return w !== "wikimedia_spoiler_notice"; })
      .map(formatEnrichWarning)
      .filter(Boolean);

    if (!res || res.ok === false) {
      var errText = (res && res.error ? formatEnrichWarning(res.error) : "") || warnMsgs.join(" ") || "Enrichment failed.";
      showFeedback(errText, "error");
      return;
    }
    if (totalAdded > 0) {
      var msg =
        "Added " +
        plural(addedE, "entity", "entities") + ", " +
        plural(addedG, "glossary term", "glossary terms") + ", " +
        plural(addedF, "fact card", "fact cards") +
        srcSuffix + ".";
      if (totalDedup > 0) {
        msg += " " + totalDedup + " already stored.";
      }
      if (warnMsgs.length) {
        msg += " Notes: " + warnMsgs.join(" ");
      }
      showFeedback(msg, "success");
      return;
    }
    if (totalDedup > 0) {
      showFeedback(
        "No new entries added: all " + totalDedup + " matched item(s) are already stored" + srcSuffix + ".",
        "warning"
      );
      return;
    }
    var reason = warnMsgs.length ? warnMsgs.join(" ") : "No matching entries returned by selected sources" + srcSuffix + ".";
    showFeedback("Enrichment returned 0 items. " + reason, "warning");
  }

  async function pollEnrichJob(jobId, runId) {
    var gen = state.pollGeneration;
    setEnrichProgress(true, "Enriching (Job #" + jobId + "): queued...", 15);
    var attempts = 0;
    while (attempts < 90) {
      if (state.pollGeneration !== gen) {
        setEnrichProgress(false);
        return;
      }
      attempts += 1;
      await new Promise(function (resolve) { setTimeout(resolve, 700); });
      if (state.pollGeneration !== gen) {
        setEnrichProgress(false);
        return;
      }
      var st = await callRpc("job_status", { job_id: jobId, run_id: runId });
      var prog = st && st.progress;
      var pct = 25;
      if (typeof prog === "number") {
        pct = prog <= 1 ? Math.round(prog * 100) : Math.round(prog);
      } else if (prog && typeof prog.fraction === "number") {
        pct = Math.round(prog.fraction * 100);
      } else if (st && st.status === "running") {
        pct = Math.min(85, 20 + attempts * 8);
      }
      var label = "Enriching (Job #" + jobId + "): " + ((st && st.message) || (st && st.status) || "running");
      setEnrichProgress(true, label, pct);
      if (st && st.terminal) {
        await refreshEntries();
        setEnrichProgress(false);
        if (st.result) {
          showEnrichOutcome(st.result);
        } else if (st.error) {
          showFeedback("Enrichment job #" + jobId + " failed: " + st.error, "error");
        } else {
          showFeedback("Enrichment job #" + jobId + " finished with no summary.", "warning");
        }
        return;
      }
    }
    setEnrichProgress(false);
    showFeedback("Enrichment job #" + jobId + " is still running in the Jobs drawer.", "warning");
  }

  async function runEnrich(opts) {
    var options = opts && typeof opts === "object" ? opts : {};
    var explicitAnilistId = options.anilistId || null;
    var explicitWikidataQid = options.wikidataQid ? String(options.wikidataQid).trim() : "";
    var confirmFuzzy = Boolean(options.confirmFuzzy);
    var isSportsAny = isSportsLeagueTarget() || isSportsEventTarget();
    var sources = [];
    if (el("src-wikidata") && el("src-wikidata").checked) sources.push("wikidata");
    if (!isSportsAny && el("src-tmdb") && !el("src-tmdb").disabled && el("src-tmdb").checked) sources.push("tmdb");
    if (isSportsAny && el("src-thesportsdb") && el("src-thesportsdb").checked) sources.push("thesportsdb");
    if (!isSportsAny && el("src-anilist") && el("src-anilist").checked) sources.push("anilist");
    if (el("src-wikimedia") && el("src-wikimedia").checked) sources.push("wikimedia");
    if (el("src-glossary") && el("src-glossary").checked) sources.push("glossary");
    if (!sources.length) {
      showFeedback("Select at least one external source.", "warning");
      return;
    }
    var rawId = explicitAnilistId || (el("enrich-anilist-id") && el("enrich-anilist-id").value ? parseInt(el("enrich-anilist-id").value, 10) : null);
    var payload = {
      sources: sources,
      target_lang: el("enrich-lang").value.trim(),
      include_wikimedia_prose: Boolean(el("src-wikimedia") && el("src-wikimedia").checked),
      confirm_fuzzy: confirmFuzzy,
    };
    if (rawId) {
      payload.anilist_id = rawId;
    }
    if (explicitWikidataQid) {
      payload.wikidata_qid = explicitWikidataQid;
    }
    if (state.selectedScope > 0) {
      payload.season = state.selectedScope;
    }
    try {
      setEnrichProgress(true, "Starting enrichment...", 10);
      var res = await callRpc("enrich", payload);
      if (res && res.queued && res.job_id) {
        await pollEnrichJob(res.job_id, res.run_id || "");
        return;
      }
      setEnrichProgress(false);
      showEnrichOutcome(res);
      await refreshEntries();
    } catch (err) {
      setEnrichProgress(false);
      showFeedback("External enrichment failed: " + (err.message || String(err)), "error");
    }
  }

  function setSuggestProgress(visible, text, pct) {
    var box = el("suggest-job-status");
    var btn = el("btn-suggest-glossary");
    if (!box) return;
    box.classList.toggle("hidden", !visible);
    if (btn) btn.disabled = Boolean(visible);
    if (visible) {
      var clamped = Math.max(5, Math.min(100, Math.round(Number(pct) || 0)));
      el("suggest-job-text").textContent = text || "Suggesting glossary terms...";
      el("suggest-job-pct").textContent = clamped + "%";
      el("suggest-job-fill").style.width = clamped + "%";
    }
  }

  function formatSuggestError(code) {
    if (code === "same_source_and_target_lang") {
      return "Source language and target language must be different.";
    }
    if (code === "no_ai_connection" || code === "ai_transform_unavailable") {
      return "No AI Subtitle Translator connection is available.";
    }
    if (code === "missing_language") {
      return "Enter both source and target language codes (for example, en and hu).";
    }
    if (code === "invalid_suggestion_json") {
      return "AI returned an unexpected format. Try again or pick another model.";
    }
    return String(code || "Glossary suggestion failed.");
  }

  function showSuggestOutcome(res) {
    if (!res || res.ok === false) {
      showFeedback(formatSuggestError(res && res.error), "error");
      return;
    }
    var added = Number(res.added || 0);
    var dedup = Number(res.deduplicated || 0);
    if (added > 0) {
      var msg = "Added " + plural(added, "glossary candidate", "glossary candidates") + " to Review Inbox";
      if (dedup > 0) msg += " (" + dedup + " already stored)";
      msg += ".";
      showFeedback(msg, "success");
      return;
    }
    if (dedup > 0) {
      showFeedback("No new glossary candidates added: all " + dedup + " suggested term(s) are already stored.", "warning");
      return;
    }
    showFeedback("AI returned 0 new glossary candidates.", "warning");
  }

  async function pollSuggestJob(jobId, runId) {
    var gen = state.pollGeneration;
    setSuggestProgress(true, "Suggesting glossary (Job #" + jobId + "): queued...", 15);
    var attempts = 0;
    while (attempts < 90) {
      if (state.pollGeneration !== gen) {
        setSuggestProgress(false);
        return;
      }
      attempts += 1;
      await new Promise(function (resolve) { setTimeout(resolve, 700); });
      if (state.pollGeneration !== gen) {
        setSuggestProgress(false);
        return;
      }
      var st = await callRpc("job_status", { job_id: jobId, run_id: runId });
      var prog = st && st.progress;
      var pct = 25;
      if (typeof prog === "number") {
        pct = prog <= 1 ? Math.round(prog * 100) : Math.round(prog);
      } else if (prog && typeof prog.fraction === "number") {
        pct = Math.round(prog.fraction * 100);
      } else if (st && st.status === "running") {
        pct = Math.min(85, 20 + attempts * 8);
      }
      var label = "Suggesting glossary (Job #" + jobId + "): " + ((st && st.message) || (st && st.status) || "running");
      setSuggestProgress(true, label, pct);
      if (st && st.terminal) {
        await refreshEntries();
        setSuggestProgress(false);
        if (st.result) {
          showSuggestOutcome(st.result);
        } else if (st.error) {
          showFeedback("Glossary suggestion job #" + jobId + " failed: " + st.error, "error");
        } else {
          showFeedback("Glossary suggestion job #" + jobId + " finished with no summary.", "warning");
        }
        return;
      }
    }
    setSuggestProgress(false);
    showFeedback("Glossary suggestion job #" + jobId + " is still running in the Jobs drawer.", "warning");
  }

  async function runSuggestGlossary() {
    var srcLang = (el("suggest-src-lang") && el("suggest-src-lang").value.trim()) || "en";
    var tgtLang = (el("suggest-tgt-lang") && el("suggest-tgt-lang").value.trim()) || "";
    if (!tgtLang) {
      showFeedback("Enter a target language code (for example, hu).", "warning");
      return;
    }
    if (srcLang.toLowerCase() === tgtLang.toLowerCase()) {
      showFeedback("Source language and target language must be different.", "warning");
      return;
    }
    var payload = {
      source_lang: srcLang,
      target_lang: tgtLang,
      max_terms: 12,
    };
    var connId = el("suggest-connection") && el("suggest-connection").value;
    if (connId) {
      payload.connection_id = connId;
    }
    try {
      setSuggestProgress(true, "Starting glossary suggestion...", 10);
      var res = await callRpc("suggest_glossary", payload);
      if (res && res.queued && res.job_id) {
        await pollSuggestJob(res.job_id, res.run_id || "");
        return;
      }
      await refreshEntries();
      setSuggestProgress(false);
      showSuggestOutcome(res);
    } catch (err) {
      setSuggestProgress(false);
      showFeedback("Glossary suggestion failed: " + (err.message || String(err)), "error");
    }
  }

  function wireEvents() {
    var saveLeagueBtn = el("btn-save-league-meta");
    if (saveLeagueBtn) {
      saveLeagueBtn.addEventListener("click", async function () {
        try {
          var res = await callRpc("set_title_meta", {
            title: el("sports-league-name").value.trim(),
            sport: el("sports-league-sport").value.trim(),
          });
          if (res && res.ok) {
            showFeedback("League metadata saved.", "success");
            await refreshEntries();
          }
        } catch (err) {
          showFeedback("Failed to save league metadata: " + (err.message || String(err)), "error");
        }
      });
    }

    var leagueSel = el("sports-league-select");
    if (leagueSel) {
      leagueSel.addEventListener("change", async function () {
        try {
          var val = leagueSel.value;
          var res = await callRpc("link_league", { league_title_key: val });
          if (res && res.ok) {
            showFeedback(val ? "Linked to league memory." : "Unlinked league memory.", "success");
            await refreshEntries();
          }
        } catch (err) {
          showFeedback("Failed to update league link: " + (err.message || String(err)), "error");
        }
      });
    }

    var tabButtons = document.querySelectorAll(".tab-btn");
    for (var i = 0; i < tabButtons.length; i++) {
      tabButtons[i].addEventListener("click", function (ev) {
        var target = ev.currentTarget;
        switchTab(target.getAttribute("data-tab"));
      });
    }

    el("btn-refresh").addEventListener("click", refreshEntries);
    el("btn-feedback-close").addEventListener("click", hideFeedback);
    el("btn-drift-rebind").addEventListener("click", function () { resolveDrift("rebind"); });
    el("btn-drift-reset").addEventListener("click", function () { resolveDrift("reset"); });

    var scopeSel = el("scope-select");
    var scopeCustomIn = el("scope-custom-input");
    var scopeApplyBtn = el("btn-scope-apply");
    if (scopeSel && scopeCustomIn && scopeApplyBtn) {
      scopeSel.addEventListener("change", function () {
        if (scopeSel.value === "__custom__") {
          scopeCustomIn.classList.remove("hidden");
          scopeApplyBtn.classList.remove("hidden");
          scopeCustomIn.focus();
          return;
        }
        scopeCustomIn.classList.add("hidden");
        scopeApplyBtn.classList.add("hidden");
        state.selectedScope = parseInt(scopeSel.value || "0", 10) || 0;
        renderAll();
      });
      scopeApplyBtn.addEventListener("click", function () {
        var val = parseInt(scopeCustomIn.value || "0", 10) || 0;
        if (val > 0) {
          if (state.customScopes.indexOf(val) === -1) {
            state.customScopes.push(val);
          }
          state.selectedScope = val;
        } else {
          state.selectedScope = 0;
        }
        scopeCustomIn.value = "";
        scopeCustomIn.classList.add("hidden");
        scopeApplyBtn.classList.add("hidden");
        renderAll();
      });
    }

    el("btn-add-entity").addEventListener("click", function () {
      var name = el("ent-name").value.trim();
      if (!name) return;
      var entSeason = el("ent-season") ? (parseInt(el("ent-season").value || "0", 10) || 0) : 0;
      runReview("add", "entity", null, {
        name: name,
        entity_type: el("ent-type").value,
        gender: el("ent-gender").value,
        role: el("ent-role").value.trim(),
        season: entSeason,
      });
      el("ent-name").value = "";
      el("ent-role").value = "";
    });

    el("btn-add-glossary").addEventListener("click", function () {
      var src = el("gl-source").value.trim();
      var tgtLang = el("gl-tgt-lang").value.trim();
      if (!src || !tgtLang) return;
      var glSeason = el("gl-season") ? (parseInt(el("gl-season").value || "0", 10) || 0) : 0;
      runReview("add", "glossary", null, {
        source_term: src,
        target_term: el("gl-target").value.trim(),
        source_lang: el("gl-src-lang").value.trim(),
        target_lang: tgtLang,
        dnt: el("gl-dnt").checked,
        season: glSeason,
      });
      el("gl-source").value = "";
      el("gl-target").value = "";
      el("gl-dnt").checked = false;
    });

    el("btn-add-register").addEventListener("click", function () {
      var fromE = el("reg-from").value.trim();
      var toE = el("reg-to").value.trim();
      var lang = el("reg-lang").value.trim();
      if (!fromE || !toE || !lang) return;
      var regSeason = el("reg-season") ? (parseInt(el("reg-season").value || "0", 10) || 0) : 0;
      runReview("add", "register", null, {
        from_entity: fromE,
        to_entity: toE,
        target_lang: lang,
        register: el("reg-value").value,
        season: regSeason,
      });
      el("reg-from").value = "";
      el("reg-to").value = "";
    });

    el("btn-add-fact").addEventListener("click", function () {
      var sum = el("fact-summary").value.trim();
      if (!sum) return;
      var explicitSeason = parseInt(el("fact-season").value || "0", 10) || 0;
      runReview("add", "fact_card", null, {
        category: el("fact-cat").value,
        season_from: explicitSeason,
        summary: sum,
      });
      el("fact-summary").value = "";
    });

    el("btn-prescan").addEventListener("click", async function () {
      try {
        var season = parseInt(el("prescan-season").value || "0", 10);
        var payload = {
          season_prescan: true,
          pre_scan: true,
          include_subtitles: true,
          include_tmdb: false,
        };
        if (season > 0) payload.season = season;
        var res = await callRpc("bootstrap", payload);
        var scanned = Number((res && res.prescan_episodes) || 0);
        if (scanned === 0) {
          showFeedback("Season Pre-Scan found 0 episodes with indexed source subtitles.", "warning");
        } else {
          var added = (res && res.added) || {};
          showFeedback(
            "Season Pre-Scan scanned " + plural(scanned, "episode", "episodes") + ": " +
              plural(added.entities || 0, "promoted entity", "promoted entities") + ", " +
              plural(added.candidates || 0, "candidate", "candidates") + ".",
            "success"
          );
        }
        await refreshEntries();
      } catch (err) {
        showFeedback("Season Pre-Scan failed: " + (err.message || String(err)), "error");
      }
    });

    el("src-wikimedia").addEventListener("change", function () {
      el("wikimedia-spoiler-notice").classList.toggle("hidden", !el("src-wikimedia").checked);
    });

    el("btn-enrich").addEventListener("click", function () {
      runEnrich({});
    });

    if (el("btn-suggest-glossary")) {
      el("btn-suggest-glossary").addEventListener("click", function () {
        runSuggestGlossary();
      });
    }

    el("tr-connection").addEventListener("change", function () {
      loadModelsForConnection(el("tr-connection").value);
    });

    el("tr-source-sub").addEventListener("change", function () {
      var data = state.data || {};
      var subs = Array.isArray(data.subtitles) ? data.subtitles : [];
      var idx = Number(el("tr-source-sub").value);
      state.userPickedSourceSubKey = subs[idx] ? subKey(subs[idx]) : "";
    });

    el("tr-target-lang").addEventListener("input", function () {
      if (!state.userPickedSourceSubKey) {
        syncSourceSubSelection();
      }
    });

    el("btn-tr-preview").addEventListener("click", async function () {
      try {
        var payload = buildTranslatePayload(true);
        var res = await callRpc("translate", payload);
        var stats = (res && res.stats) || {};
        var pack = (res && res.context_pack) || {};
        var summaryBits = [
          (stats.estimated_tokens || pack.estimated_tokens || 0) + " / " + (stats.token_budget || pack.token_budget || 550) + " tokens",
          plural((pack.glossary || []).length, "glossary term", "glossary terms"),
          plural((pack.characters || pack.entities || []).length, "character", "characters"),
          plural((pack.relationships || pack.registers || []).length, "register", "registers"),
          plural((pack.notes || []).length, "note", "notes"),
        ];
        el("tr-preview-stats").textContent = summaryBits.join(", ");
        el("tr-preview-prompt").textContent = (res && res.system_prompt_preview) || "";
        var previewBox = el("tr-preview-box");
        previewBox.classList.remove("hidden");
        hideFeedback();
        previewBox.scrollIntoView({ behavior: "instant", block: "nearest" });
      } catch (err) {
        showFeedback("Preview failed: " + (err.message || String(err)), "error");
      }
    });

    el("btn-tr-run").addEventListener("click", async function () {
      var payload = buildTranslatePayload(false);
      el("tr-result-box").classList.add("hidden");
      setTranslateProgress(true, "Starting translation...", 5);
      try {
        var res = await callRpc("translate", payload);
        if (res && res.queued && res.job_id) {
          await pollTranslateJob(res.job_id, res.run_id || "", payload.target_lang);
          return;
        }
        setTranslateProgress(false);
        showTranslateOutcome(res, payload.target_lang);
        await refreshEntries();
      } catch (err) {
        setTranslateProgress(false);
        showFeedback("Translation failed: " + (err.message || String(err)), "error");
      }
    });

    el("btn-attach-preset").addEventListener("click", async function () {
      var presetId = el("preset-attach-select").value;
      if (!presetId) {
        showFeedback("Select a glossary preset to attach.", "warning");
        return;
      }
      var prio = Number(el("preset-attach-priority").value || 0);
      try {
        var res = await callRpc("attach_preset", { preset_id: presetId, priority: prio });
        if (res && res.ok === false) {
          showFeedback("Attach failed: " + (res.error || "unknown error"), "error");
          return;
        }
        showFeedback("Attached preset: " + ((res && res.preset_name) || presetId), "success");
        await refreshEntries();
      } catch (err) {
        showFeedback("Attach failed: " + (err.message || String(err)), "error");
      }
    });

    el("btn-create-preset").addEventListener("click", async function () {
      var name = el("preset-new-name").value.trim();
      var tlang = el("preset-new-tlang").value.trim() || "*";
      var desc = el("preset-new-desc").value.trim();
      if (!name) {
        showFeedback("Enter a preset name.", "warning");
        return;
      }
      try {
        var res = await callRpc("create_preset", {
          name: name,
          target_lang: tlang,
          description: desc,
        });
        if (res && res.ok === false) {
          showFeedback("Create preset failed: " + (res.error || "invalid input"), "error");
          return;
        }
        if (res && res.preset && res.preset.preset_id) {
          state.selectedPresetId = res.preset.preset_id;
        }
        el("preset-new-name").value = "";
        el("preset-new-desc").value = "";
        showFeedback("Created preset: " + name, "success");
        await refreshEntries();
      } catch (err) {
        showFeedback("Create preset failed: " + (err.message || String(err)), "error");
      }
    });

    el("preset-manage-select").addEventListener("change", function () {
      state.selectedPresetId = el("preset-manage-select").value;
      var peTlang = el("pe-tlang");
      if (peTlang) delete peTlang.dataset.touched;
      renderPresets();
    });

    el("pe-tlang").addEventListener("input", function () {
      el("pe-tlang").dataset.touched = "1";
    });

    el("btn-add-preset-entry").addEventListener("click", async function () {
      var presetId = state.selectedPresetId || el("preset-manage-select").value;
      var src = el("pe-source").value.trim();
      var tgt = el("pe-target").value.trim();
      var tlang = el("pe-tlang").value.trim() || "*";
      var dnt = Boolean(el("pe-dnt").checked);
      if (!presetId || !src || (!dnt && !tgt)) {
        showFeedback("Select a preset and enter source and target terms.", "warning");
        return;
      }
      try {
        var res = await callRpc("upsert_preset_entry", {
          preset_id: presetId,
          source_term: src,
          target_term: tgt,
          target_lang: tlang,
          dnt: dnt,
        });
        if (res && res.ok === false) {
          showFeedback("Add preset term failed: " + (res.error || "invalid input"), "error");
          return;
        }
        el("pe-source").value = "";
        el("pe-target").value = "";
        el("pe-dnt").checked = false;
        showFeedback("Added preset term: " + src, "success");
        await refreshEntries();
      } catch (err) {
        showFeedback("Add preset term failed: " + (err.message || String(err)), "error");
      }
    });

    el("btn-export-preset").addEventListener("click", async function () {
      var presetId = state.selectedPresetId || el("preset-manage-select").value;
      if (!presetId) return;
      try {
        var pack = await callRpc("export_preset_pack", { preset_id: presetId });
        var safeName = presetId.replace(/[^a-zA-Z0-9._-]+/g, "_") + ".preset-pack.json";
        if (state.bridge && typeof state.bridge.download === "function") {
          state.bridge.download(safeName, JSON.stringify(pack, null, 2), "application/json");
        }
        showFeedback("Exported preset JSON pack: " + safeName, "success");
      } catch (err) {
        showFeedback("Preset export failed: " + (err.message || String(err)), "error");
      }
    });

    el("btn-delete-preset").addEventListener("click", async function () {
      var presetId = state.selectedPresetId || el("preset-manage-select").value;
      if (!presetId) return;
      try {
        await callRpc("delete_preset", { preset_id: presetId });
        state.selectedPresetId = "";
        showFeedback("Deleted glossary preset.", "success");
        await refreshEntries();
      } catch (err) {
        showFeedback("Delete preset failed: " + (err.message || String(err)), "error");
      }
    });

    el("btn-export").addEventListener("click", async function () {
      try {
        var includeExternal = !el("export-pinned-only").checked;
        var pack = await callRpc("export_pack", { include_external: includeExternal });
        var safeName = String((state.data && state.data.title_key) || "context-memory")
          .replace(/[^a-zA-Z0-9._-]+/g, "_") + ".context-pack.json";
        if (state.bridge && typeof state.bridge.download === "function") {
          state.bridge.download(safeName, JSON.stringify(pack, null, 2), "application/json");
        }
        showFeedback("Exported JSON pack: " + safeName, "success");
      } catch (err) {
        showFeedback("Export failed: " + (err.message || String(err)), "error");
      }
    });

    el("import-file").addEventListener("change", function (ev) {
      var file = ev.target.files && ev.target.files[0];
      if (!file) return;
      var reader = new FileReader();
      reader.onload = function () {
        el("import-json").value = String(reader.result || "");
      };
      reader.readAsText(file);
    });

    el("btn-import").addEventListener("click", async function () {
      var raw = el("import-json").value.trim();
      if (!raw) {
        showFeedback("Select a JSON file or paste pack JSON first.", "warning");
        return;
      }
      var parsed;
      try {
        parsed = JSON.parse(raw);
      } catch (_err) {
        showFeedback("Invalid JSON pack syntax.", "error");
        return;
      }
      try {
        var res = await callRpc("import_pack", { pack: parsed });
        var imp = (res && res.imported) || {};
        var presetSuffix = imp.presets ? (", " + imp.presets + " presets (" + (imp.preset_entries || 0) + " terms)") : "";
        showFeedback(
          "Imported into Review Inbox: " +
            (imp.entities || 0) + " entities, " +
            (imp.glossary || 0) + " glossary, " +
            (imp.registers || 0) + " registers, " +
            (imp.fact_cards || 0) + " fact cards" + presetSuffix + ".",
          "success"
        );
        el("import-json").value = "";
        await refreshEntries();
      } catch (err) {
        showFeedback("Import failed: " + (err.message || String(err)), "error");
      }
    });

    el("btn-compact").addEventListener("click", async function () {
      try {
        var res = await callRpc("compact", { force: true });
        showFeedback("Compaction complete. Reclaimed " + formatBytes(res && res.reclaimed_bytes) + ".", "success");
        await refreshEntries();
      } catch (err) {
        showFeedback("Compaction failed: " + (err.message || String(err)), "error");
      }
    });

    el("btn-reset-arm").addEventListener("click", function () {
      el("btn-reset-arm").classList.add("hidden");
      el("reset-confirm-wrap").classList.remove("hidden");
    });

    el("btn-reset-cancel").addEventListener("click", function () {
      el("reset-confirm-wrap").classList.add("hidden");
      el("btn-reset-arm").classList.remove("hidden");
    });

    el("btn-reset-confirm").addEventListener("click", async function () {
      try {
        await callRpc("delete_title", {});
        el("reset-confirm-wrap").classList.add("hidden");
        el("btn-reset-arm").classList.remove("hidden");
        showFeedback("Title memory cleared.", "success");
        await refreshEntries();
      } catch (err) {
        showFeedback("Reset failed: " + (err.message || String(err)), "error");
      }
    });
  }

  async function bootBridge() {
    if (!window.BazarrPluginUI || typeof window.BazarrPluginUI.connect !== "function") {
      showFeedback("Bazarr UI bridge script did not load.", "error");
      return;
    }
    try {
      var bridge = await window.BazarrPluginUI.connect();
      state.bridge = bridge;
      state.initialized = true;
      var tgt = bridge.target || {};
      state.mediaType = tgt.media_type || "";
      state.mediaEntity = tgt.entity || "";
      state.mediaId = tgt.id || 0;
      state.arrInstanceId = tgt.arr_instance_id !== undefined ? tgt.arr_instance_id : null;
      if (bridge.theme) {
        applyTheme(bridge.theme);
      }
      syncAccentContrast();
      requestAnimationFrame(syncAccentContrast);
      if (typeof bridge.onThemeChange === "function") {
        bridge.onThemeChange(function (nextTheme) {
          applyTheme(nextTheme);
          requestAnimationFrame(syncAccentContrast);
        });
      }
      if (typeof bridge.onUpdate === "function") {
        bridge.onUpdate(function (update) {
          if (update && update.target) {
            state.mediaType = update.target.media_type || "";
            state.mediaEntity = update.target.entity || "";
            state.mediaId = update.target.id || 0;
            state.arrInstanceId =
              update.target.arr_instance_id !== undefined ? update.target.arr_instance_id : null;
            state.selectedScope = 0;
            state.scopeAutoInitialized = false;
            state.sourcesPrefSet = false;
            state.domainDefaultsSet = false;
            state.langDefaultsSet = false;
            state.userPickedSourceSubKey = "";
            state.customScopes = [];
            state.editing = null;
            state.pollGeneration += 1;
            setEnrichProgress(false);
            setSuggestProgress(false);
            setTranslateProgress(false);
            hideFeedback();
          }
          refreshEntries();
        });
      }
      await refreshEntries();
    } catch (err) {
      showFeedback("Failed to connect host UI bridge: " + (err.message || String(err)), "error");
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    wireEvents();
    bootBridge();
  });
})();
