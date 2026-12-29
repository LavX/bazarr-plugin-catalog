"use strict";

(function () {
  // The host starts a process for every request, so a long library check is asked about less often.
  var FIX_REFRESH_MS = 2500;
  var LIBRARY_REFRESH_MS = 10000;
  var LABELS = { resync: "Resync", replace: "Replace", ignore: "Ignore", unignore: "Stop ignoring" };
  var WORKING = { resync: "Resyncing", replace: "Looking for another subtitle" };

  var bridge = null;
  var show = "open";
  var offset = 0;
  var pageSize = 50;
  // Queued fixes by subtitle: what runs, and the host job that does it.
  var working = {};
  // What went wrong last. It stays until the next click, also when the list is read again.
  var failure = "";
  var timer = 0;
  var latest = 0;

  function el(id) {
    return document.getElementById(id);
  }

  function make(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function number(value) {
    return Number(value || 0).toLocaleString();
  }

  function rowId(row) {
    var target = row.target;
    var ref = row.subtitle_ref;
    return [target.media_type, target.id, target.arr_instance_id, ref.language, ref.hi, ref.forced].join("|");
  }

  function languageName(ref) {
    var special = { pb: "pt-BR", zt: "zh-Hant", ea: "es-419" };
    var name = ref.language;
    try {
      name = new Intl.DisplayNames(["en"], { type: "language" }).of(special[ref.language] || ref.language);
    } catch {
      name = ref.language.toUpperCase();
    }
    return name + (ref.hi ? ", hearing impaired" : "") + (ref.forced ? ", forced" : "");
  }

  function showError(message) {
    el("error").textContent = message || "";
    el("error").hidden = !message;
  }

  function explain(error) {
    return (error && error.message) || "That did not work. Try again.";
  }

  function button(row, action) {
    var node = make("button", action === "ignore" || action === "unignore" ? "button quiet" : "button", LABELS[action]);
    node.type = "button";
    node.dataset.row = rowId(row);
    node.dataset.action = action;
    node.setAttribute("aria-label", LABELS[action] + ": " + row.title + ", " + languageName(row.subtitle_ref));
    node.addEventListener("click", function () {
      act(row, action);
    });
    return node;
  }

  function renderRow(row) {
    var item = make("li", "row " + row.status);
    var name = make("div", "name");
    var title = make("div", "title", row.title);
    title.title = row.title;
    name.append(title, make("div", "language", languageName(row.subtitle_ref)));

    var job = working[rowId(row)];
    var problem = make("div", "problem");
    problem.append(make("div", "what", row.problems.join(". ")));
    if (job || row.note) problem.append(make("div", "note", job ? WORKING[job.action] : row.note));

    var actions = make("div", "actions");
    (show === "ignored" ? ["unignore"] : row.fixes.concat("ignore")).forEach(function (action) {
      var node = button(row, action);
      node.disabled = Boolean(job);
      actions.append(node);
    });
    item.append(name, problem, actions);
    return item;
  }

  function renderEmpty(data) {
    var counts = data.counts;
    var title = "Nothing ignored";
    var text = "Subtitles that you ignore are kept here until their file changes.";
    if (show === "open" && data.library_running) {
      title = "No problems so far";
      text = "Problems appear here while the library is being checked.";
    } else if (show === "open" && !counts.checked) {
      title = "No subtitles checked yet";
      text = "New downloads are checked when they arrive. Check library looks at the subtitles you already have.";
    } else if (show === "open") {
      title = "No problems found";
      text = "Every checked subtitle looks fine.";
    }
    el("empty-title").textContent = title;
    el("empty-text").textContent = text;
  }

  function render(data) {
    var counts = data.counts;
    var focused = document.activeElement && document.activeElement.dataset;
    var keep = focused && focused.row ? { row: focused.row, action: focused.action } : null;

    var summary = number(counts.checked) + (counts.checked === 1 ? " subtitle checked" : " subtitles checked");
    if (data.can_time && counts.timing_open) {
      summary += ", " + number(counts.timing_open) + " still waiting for the timing check";
    }
    if (data.library_running) summary = "Checking the library. " + summary;
    // With nothing checked, the empty page says so.
    else if (!counts.checked) summary = "";
    el("summary").textContent = summary;
    el("check-library").textContent = data.library_running ? "Checking" : "Check library";
    el("check-library").disabled = data.library_running;
    el("count-open").textContent = number(counts.bad + counts.unsure);
    el("count-ignored").textContent = number(counts.ignored);

    var missing = [];
    if (!data.can_time) missing.push("Timing and length are not checked. That needs a newer Bazarr+.");
    if (!data.can_read_language) missing.push("The language check cannot run on this machine.");
    el("notice").textContent = missing.join(" ");
    el("notice").hidden = !missing.length;

    el("list").inert = false;
    el("list").replaceChildren.apply(el("list"), data.items.map(renderRow));
    el("empty").hidden = data.items.length > 0;
    if (!data.items.length) renderEmpty(data);
    el("pages").hidden = !offset && !data.more;
    el("previous").disabled = !offset;
    el("next").disabled = !data.more;

    if (keep) {
      var buttons = Array.from(document.querySelectorAll("button[data-row]"));
      var same = buttons.find(function (node) {
        return node.dataset.row === keep.row && node.dataset.action === keep.action && !node.disabled;
      });
      if (same) same.focus();
    }
  }

  async function refresh() {
    var turn = ++latest;
    window.clearTimeout(timer);
    var jobs = Object.values(working).map(function (job) {
      return job.id;
    });
    var data;
    try {
      data = await bridge.callPanelAction("list", { show: show, offset: offset, jobs: jobs });
    } catch (error) {
      if (turn !== latest) return;
      showError(explain(error));
      timer = window.setTimeout(refresh, LIBRARY_REFRESH_MS);
      return;
    }
    // A newer request is on its way, and this answer is about another view or page.
    if (turn !== latest) return;
    var finished = false;
    Object.keys(working).forEach(function (id) {
      var job = working[id];
      var state = data.jobs[job.id];
      if (!jobs.includes(job.id) || state === "pending" || state === "running") return;
      if (state === "failed") failure = LABELS[job.action] + " did not work for " + job.title + ". The job list says why.";
      delete working[id];
      finished = true;
    });
    showError(failure);
    if (offset && !data.items.length) {
      offset = Math.max(0, offset - pageSize);
      return refresh();
    }
    render(data);
    if (finished) return refresh();
    if (Object.keys(working).length) timer = window.setTimeout(refresh, FIX_REFRESH_MS);
    else if (data.library_running) timer = window.setTimeout(refresh, LIBRARY_REFRESH_MS);
  }

  async function act(row, action) {
    var id = rowId(row);
    if (working[id]) return;
    failure = "";
    showError("");
    document.querySelectorAll("button[data-row]").forEach(function (node) {
      if (node.dataset.row === id) node.disabled = true;
    });
    try {
      var reply = await bridge.callPanelAction(action, {
        target: row.target,
        subtitle_ref: row.subtitle_ref,
        file_version: row.file_version,
      });
      if (reply && typeof reply.job_id === "number") working[id] = { id: reply.job_id, action: action, title: row.title };
    } catch (error) {
      failure = explain(error);
    }
    await refresh();
  }

  async function checkLibrary() {
    failure = "";
    showError("");
    el("check-library").disabled = true;
    try {
      await bridge.callPanelAction("check_library", {});
      await refresh();
    } catch (error) {
      el("check-library").disabled = false;
      showError(explain(error));
    }
  }

  function choose(view) {
    show = view;
    failure = "";
    offset = 0;
    el("view-open").setAttribute("aria-pressed", String(view === "open"));
    el("view-ignored").setAttribute("aria-pressed", String(view === "ignored"));
    el("list").inert = true;
    refresh();
  }

  function turnPage(step) {
    offset = Math.max(0, offset + step * pageSize);
    window.scrollTo(0, 0);
    el("list").inert = true;
    refresh();
  }

  async function start() {
    el("check-library").addEventListener("click", checkLibrary);
    el("view-open").addEventListener("click", choose.bind(null, "open"));
    el("view-ignored").addEventListener("click", choose.bind(null, "ignored"));
    el("previous").addEventListener("click", turnPage.bind(null, -1));
    el("next").addEventListener("click", turnPage.bind(null, 1));
    try {
      if (!window.BazarrPluginUI) throw new Error("This page did not load completely. Reload it.");
      bridge = await window.BazarrPluginUI.connect();
    } catch (error) {
      el("summary").textContent = "";
      showError(explain(error));
      return;
    }
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) refresh();
    });
    await refresh();
  }

  start();
})();
