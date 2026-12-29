"use strict";

(function () {
  function h(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function section(title) {
    const sec = h("section", "insp-section");
    if (title) sec.appendChild(h("h3", "insp-section-title", title));
    return sec;
  }

  function field(label, control, help) {
    const wrap = h("div", "field");
    if (label) {
      const lbl = h("label", "field-label", label);
      if (control.id) lbl.htmlFor = control.id;
      wrap.appendChild(lbl);
    }
    wrap.appendChild(control);
    if (help) wrap.appendChild(h("div", "field-help", help));
    return wrap;
  }

  function textInput(value, placeholder, onChange, opts) {
    const input = h("input", "input" + (opts && opts.mono ? " mono" : ""));
    input.type = (opts && opts.type) || "text";
    if (opts && opts.id) input.id = opts.id;
    if (opts && opts.min != null) input.min = String(opts.min);
    if (opts && opts.max != null) input.max = String(opts.max);
    if (opts && opts.step != null) input.step = String(opts.step);
    if (opts && opts.readOnly) input.readOnly = true;
    input.value = value == null ? "" : String(value);
    if (placeholder) input.placeholder = placeholder;
    if (onChange) {
      input.addEventListener("input", () => onChange(input.value, false));
      input.addEventListener("change", () => onChange(input.value, true));
    }
    return input;
  }

  function textareaInput(value, placeholder, onChange, opts) {
    const area = h("textarea", "textarea" + (opts && opts.mono ? " mono" : ""));
    area.value = value == null ? "" : String(value);
    if (placeholder) area.placeholder = placeholder;
    if (opts && opts.rows) area.rows = opts.rows;
    area.addEventListener("input", () => onChange(area.value, false));
    area.addEventListener("change", () => onChange(area.value, true));
    return area;
  }

  function selectInput(value, options, onChange) {
    const sel = h("select", "select");
    for (const opt of options) {
      const o = document.createElement("option");
      o.value = opt.value;
      o.textContent = opt.label;
      if (String(value) === String(opt.value)) o.selected = true;
      sel.appendChild(o);
    }
    sel.addEventListener("change", () => onChange(sel.value));
    return sel;
  }

  function switchRow(label, checked, onChange, hint) {
    const row = h("label", "switch-row");
    row.appendChild(h("span", "switch-text", label));
    const input = h("input", "switch-input");
    input.type = "checkbox";
    input.checked = Boolean(checked);
    input.addEventListener("change", () => onChange(input.checked));
    const track = h("span", "switch-track");
    track.setAttribute("aria-hidden", "true");
    track.appendChild(h("span", "switch-thumb"));
    row.appendChild(input);
    row.appendChild(track);
    if (!hint) return row;
    const wrap = h("div", "switch-field");
    wrap.appendChild(row);
    wrap.appendChild(h("div", "field-help", hint));
    return wrap;
  }

  function checkGrid(items, selectedList, onChange) {
    const grid = h("div", "check-grid");
    const current = new Set(selectedList || []);
    for (const item of items) {
      const val = typeof item === "string" ? item : item.value;
      const lblText = typeof item === "string" ? item : item.label;
      const lbl = h("label", "check-item");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = current.has(val);
      cb.addEventListener("change", () => {
        const next = new Set(selectedList || []);
        if (cb.checked) next.add(val);
        else next.delete(val);
        onChange(Array.from(next));
      });
      lbl.appendChild(cb);
      lbl.appendChild(h("span", "", lblText));
      grid.appendChild(lbl);
    }
    return grid;
  }

  function parseCsv(raw, lower) {
    return String(raw || "")
      .split(",")
      .map((s) => (lower ? s.trim().toLowerCase() : s.trim()))
      .filter(Boolean);
  }

  function renderErrors(body, errors) {
    if (!errors || !errors.length) return;
    const box = h("div", "insp-error-box");
    box.textContent = errors.join(" ");
    body.appendChild(box);
  }

  function setHeader(els, title, subtitle, iconName, color) {
    els.title.textContent = title;
    els.subtitle.textContent = subtitle;
    clear(els.icon);
    els.icon.style.setProperty("--node-color", color);
    els.icon.appendChild(window.WFGraph.svgIcon(iconName, 16));
  }

  function renderEntry(els, wf, errors, api) {
    const G = window.WFGraph;
    setHeader(els, "Workflow settings", "Entry point, modes, and matching rules", "play", "var(--cat-entry)");
    renderErrors(els.body, errors);

    const general = section("General");
    general.appendChild(
      field(
        "Name",
        textInput(wf.name, "Workflow name", (val) => {
          wf.name = val;
          api.mutated({ canvas: true, topbar: true });
        }),
      ),
    );
    general.appendChild(
      field(
        "Workflow ID",
        textInput(wf.id, "my_workflow", (val, commit) => {
          wf.id = val.trim();
          api.mutated({ canvas: true, topbar: true, snapshot: commit });
        }, { mono: true }),
        "Lowercase letters, digits, underscores, or hyphens.",
      ),
    );
    general.appendChild(
      field(
        "Description",
        textareaInput(wf.description || "", "What this pipeline does", (val) => {
          wf.description = val;
          api.mutated({ topbar: true });
        }, { rows: 2 }),
      ),
    );
    general.appendChild(
      switchRow("Enabled", wf.enabled !== false, (checked) => {
        api.snapshot();
        wf.enabled = checked;
        api.mutated({ canvas: true, topbar: true });
      }),
    );
    els.body.appendChild(general);

    const modes = section("Modes");
    const modeList = Array.isArray(wf.modes) ? wf.modes : ["manual"];
    modes.appendChild(
      switchRow("Manual action", modeList.includes("manual"), (checked) => {
        api.snapshot();
        const set = new Set(wf.modes || []);
        if (checked) set.add("manual");
        else set.delete("manual");
        wf.modes = Array.from(set);
        api.mutated({ canvas: true, topbar: true });
      }),
    );
    modes.appendChild(
      switchRow("Provider fallback", modeList.includes("provider"), (checked) => {
        api.snapshot();
        const set = new Set(wf.modes || []);
        if (checked) set.add("provider");
        else set.delete("provider");
        wf.modes = Array.from(set);
        api.mutated({ canvas: true, topbar: true });
      }),
    );
    modes.appendChild(h("div", "field-help", "Provider fallback makes this workflow selectable as a pinned fallback on language profiles."));
    modes.appendChild(
      switchRow("Allow upgrades", Boolean(wf.allow_upgrades), (checked) => {
        api.snapshot();
        wf.allow_upgrades = checked;
        api.mutated({});
      }),
    );
    modes.appendChild(
      field(
        "Max duration (seconds)",
        textInput(wf.max_duration_seconds || 1800, "1800", (val, commit) => {
          const n = parseInt(val, 10);
          if (Number.isFinite(n) && n > 0) wf.max_duration_seconds = n;
          api.mutated({ snapshot: commit });
        }, { type: "number", min: 1, max: 86400 }),
      ),
    );
    els.body.appendChild(modes);

    const match = wf.match || (wf.match = {
      media_types: G.MEDIA_TYPES.slice(),
      target_languages: ["*"],
      hi: "any",
      forced: "any",
      requires_existing_subtitle: false,
    });
    const matchSec = section("Matching");
    matchSec.appendChild(
      field(
        "Media types",
        checkGrid(G.MEDIA_TYPES, match.media_types || G.MEDIA_TYPES, (next) => {
          api.snapshot();
          match.media_types = next.length ? next : G.MEDIA_TYPES.slice();
          api.mutated({ canvas: true });
        }),
      ),
    );
    matchSec.appendChild(
      field(
        "Target languages",
        textInput((match.target_languages || ["*"]).join(", "), "* or en, hu", (val, commit) => {
          const parsed = parseCsv(val, true);
          match.target_languages = parsed.length ? parsed : ["*"];
          api.mutated({ snapshot: commit });
        }),
        "Use * for all languages or comma-separated codes.",
      ),
    );
    const triOpts = [
      { value: "any", label: "Any" },
      { value: "only", label: "Only" },
      { value: "exclude", label: "Exclude" },
    ];
    const triRow = h("div", "field-row");
    triRow.appendChild(
      field("Hearing impaired", selectInput(match.hi || "any", triOpts, (v) => {
        api.snapshot();
        match.hi = v;
        api.mutated({});
      })),
    );
    triRow.appendChild(
      field("Forced", selectInput(match.forced || "any", triOpts, (v) => {
        api.snapshot();
        match.forced = v;
        api.mutated({});
      })),
    );
    matchSec.appendChild(triRow);
    matchSec.appendChild(
      switchRow("Requires existing subtitle", Boolean(match.requires_existing_subtitle), (checked) => {
        api.snapshot();
        match.requires_existing_subtitle = checked;
        api.mutated({ canvas: true, inspector: true });
      }),
    );
    els.body.appendChild(matchSec);

    const actions = h("div", "insp-footer-actions");
    const dupBtn = h("button", "btn btn-subtle btn-sm", "Duplicate");
    dupBtn.type = "button";
    dupBtn.addEventListener("click", () => api.duplicateWorkflow());
    const delBtn = h("button", "btn btn-danger btn-sm", "Delete");
    delBtn.type = "button";
    delBtn.addEventListener("click", () => api.deleteWorkflow());
    actions.appendChild(dupBtn);
    actions.appendChild(delBtn);
    els.body.appendChild(actions);
  }

  function renderTask(els, wf, errors, api) {
    const task = wf.task;
    if (!task) return;
    setHeader(els, "Scheduled task", "Registered under System, Tasks", "clock", "var(--cat-trigger)");
    renderErrors(els.body, errors);

    const sched = task.schedule || (task.schedule = { type: "manual" });
    const sec = section("Schedule");
    sec.appendChild(
      switchRow("Enabled", Boolean(task.enabled), (checked) => {
        api.snapshot();
        task.enabled = checked;
        api.mutated({ canvas: true, topbar: true });
      }),
    );
    sec.appendChild(
      field(
        "Schedule type",
        selectInput(
          sched.type || "manual",
          [
            { value: "manual", label: "Manual only" },
            { value: "interval", label: "Interval" },
            { value: "cron", label: "Cron (5 fields)" },
          ],
          (val) => {
            api.snapshot();
            if (val === "manual") task.schedule = { type: "manual" };
            else if (val === "interval") task.schedule = { type: "interval", hours: 6 };
            else task.schedule = { type: "cron", expression: "30 3 * * *" };
            api.mutated({ canvas: true, topbar: true, inspector: true });
          },
        ),
      ),
    );

    if (sched.type === "interval") {
      const unit = sched.days ? "days" : sched.hours ? "hours" : "minutes";
      const amount = sched[unit] || (unit === "minutes" ? 60 : 1);
      const row = h("div", "field-row");
      row.appendChild(
        field(
          "Every",
          textInput(amount, "6", (val, commit) => {
            const n = parseInt(val, 10);
            if (Number.isFinite(n) && n > 0) {
              task.schedule = { type: "interval" };
              task.schedule[unit] = n;
              api.mutated({ canvas: true, snapshot: commit });
            }
          }, { type: "number", min: unit === "minutes" ? 15 : 1, max: unit === "days" ? 365 : 10000 }),
        ),
      );
      row.appendChild(
        field(
          "Unit",
          selectInput(
            unit,
            [
              { value: "minutes", label: "Minutes (min 15)" },
              { value: "hours", label: "Hours" },
              { value: "days", label: "Days (max 365)" },
            ],
            (u) => {
              api.snapshot();
              task.schedule = { type: "interval" };
              task.schedule[u] = u === "minutes" ? Math.max(15, amount) : 1;
              api.mutated({ canvas: true, inspector: true });
            },
          ),
        ),
      );
      sec.appendChild(row);
    } else if (sched.type === "cron") {
      sec.appendChild(
        field(
          "Expression",
          textInput(sched.expression || "", "30 3 * * *", (val, commit) => {
            sched.expression = val;
            api.mutated({ canvas: true, snapshot: commit });
          }, { mono: true }),
          "Format: minute hour day month weekday (0 is Sunday, minimum 15 minutes apart).",
        ),
      );
      const presets = h("div", "cron-presets");
      for (const p of [
        { label: "Hourly", expr: "0 * * * *" },
        { label: "Every 6h", expr: "0 */6 * * *" },
        { label: "Daily 03:30", expr: "30 3 * * *" },
        { label: "Weekly Sun", expr: "0 4 * * 0" },
      ]) {
        const b = h("button", "cron-preset-btn", p.label);
        b.type = "button";
        b.addEventListener("click", () => {
          api.snapshot();
          sched.expression = p.expr;
          api.mutated({ canvas: true, inspector: true });
        });
        presets.appendChild(b);
      }
      sec.appendChild(presets);
    }
    els.body.appendChild(sec);

    const sweep = section("Sweep scope");
    sweep.appendChild(
      field(
        "Items to scan",
        selectInput(
          task.scope || "existing_subtitles",
          [
            { value: "missing_subtitles", label: "Missing subtitles" },
            { value: "existing_subtitles", label: "Existing subtitles" },
            { value: "all_matching", label: "All matching items" },
          ],
          (val) => {
            api.snapshot();
            task.scope = val;
            api.mutated({ canvas: true });
          },
        ),
      ),
    );
    sweep.appendChild(
      field(
        "Max items per run",
        textInput(task.max_items_per_run || 25, "25", (val, commit) => {
          const n = parseInt(val, 10);
          if (Number.isFinite(n) && n >= 1 && n <= 500) task.max_items_per_run = n;
          api.mutated({ snapshot: commit });
        }, { type: "number", min: 1, max: 500 }),
      ),
    );
    sweep.appendChild(
      switchRow("Only unprocessed items", task.only_unprocessed !== false, (c) => {
        api.snapshot();
        task.only_unprocessed = c;
        api.mutated({});
      }),
    );
    sweep.appendChild(
      switchRow("Continue on error", task.continue_on_error !== false, (c) => {
        api.snapshot();
        task.continue_on_error = c;
        api.mutated({});
      }),
    );
    sweep.appendChild(
      field(
        "Profile IDs (optional)",
        textInput((task.profile_ids || []).join(", "), "1, 2", (val, commit) => {
          task.profile_ids = parseCsv(val, false)
            .map((x) => parseInt(x, 10))
            .filter((n) => Number.isFinite(n) && n > 0);
          api.mutated({ snapshot: commit });
        }),
      ),
    );
    els.body.appendChild(sweep);

    const actions = h("div", "insp-footer-actions");
    const del = h("button", "btn btn-danger btn-sm", "Remove schedule");
    del.type = "button";
    del.addEventListener("click", () => api.deleteNode("task"));
    actions.appendChild(del);
    els.body.appendChild(actions);
  }

  function renderTrigger(els, wf, index, errors, api) {
    const G = window.WFGraph;
    const trig = (wf.triggers || [])[index];
    if (!trig) return;
    const key = "trig:" + index;

    if (trig.type === "webhook") {
      setHeader(els, "Webhook trigger", "Authenticated inbound POST", "webhook", "var(--cat-trigger)");
      renderErrors(els.body, errors);
      const sec = section("Endpoint");
      const hookId = trig.id || wf.id || "hook";
      const pathPreview = textInput("/api/webhooks/plugins/workflow/" + hookId, "", null, { mono: true, readOnly: true });
      const copyBtn = h("button", "btn btn-subtle btn-sm", "Copy");
      copyBtn.type = "button";
      copyBtn.addEventListener("click", () => api.copyText(pathPreview.value, "Copied webhook path."));
      const urlRow = h("div", "input-with-btn");
      urlRow.appendChild(pathPreview);
      urlRow.appendChild(copyBtn);
      sec.appendChild(field("POST path", urlRow, "Send X-API-KEY header and application/json body."));
      sec.appendChild(
        field(
          "Webhook ID",
          textInput(trig.id || "", "my_hook", (val, commit) => {
            trig.id = val.trim();
            pathPreview.value = "/api/webhooks/plugins/workflow/" + (trig.id || wf.id || "hook");
            api.mutated({ canvas: true, snapshot: commit });
          }, { mono: true }),
        ),
      );
      sec.appendChild(
        switchRow("Enabled", Boolean(trig.enabled), (c) => {
          api.snapshot();
          trig.enabled = c;
          api.mutated({ canvas: true });
        }),
      );
      sec.appendChild(
        switchRow("Require HMAC signature", Boolean(trig.require_signature), (c) => {
          api.snapshot();
          trig.require_signature = c;
          if (c && !trig.secret_field) trig.secret_field = "webhook_secret";
          api.mutated({ canvas: true, inspector: true });
        }),
      );
      if (trig.require_signature) {
        const secBtn = h("button", "btn-link", api.hasWebhookSecret() ? "Update webhook secret" : "Configure webhook secret");
        secBtn.type = "button";
        secBtn.addEventListener("click", () => api.openSecretModal());
        sec.appendChild(secBtn);
      }
      els.body.appendChild(sec);

      const limits = section("Limits");
      limits.appendChild(
        switchRow("Allow batch (ids array)", Boolean(trig.allow_batch), (c) => {
          api.snapshot();
          trig.allow_batch = c;
          api.mutated({});
        }),
      );
      limits.appendChild(
        switchRow("Allow param overrides", Boolean(trig.allow_param_overrides), (c) => {
          api.snapshot();
          trig.allow_param_overrides = c;
          api.mutated({});
        }),
      );
      const row = h("div", "field-row");
      row.appendChild(
        field("Max targets", textInput(trig.max_targets || 10, "10", (v, commit) => {
          const n = parseInt(v, 10);
          if (Number.isFinite(n) && n >= 1 && n <= 100) trig.max_targets = n;
          api.mutated({ snapshot: commit });
        }, { type: "number", min: 1, max: 100 })),
      );
      row.appendChild(
        field("Rate limit (per min)", textInput(trig.rate_limit_per_minute || 30, "30", (v, commit) => {
          const n = parseInt(v, 10);
          if (Number.isFinite(n) && n >= 1 && n <= 120) trig.rate_limit_per_minute = n;
          api.mutated({ snapshot: commit });
        }, { type: "number", min: 1, max: 120 })),
      );
      limits.appendChild(row);
      els.body.appendChild(limits);
    } else {
      setHeader(els, "Event trigger", "React to Bazarr+ events", "bolt", "var(--cat-trigger)");
      renderErrors(els.body, errors);
      const sec = section("Event");
      sec.appendChild(
        field(
          "Event type",
          selectInput(trig.event || "subtitle_downloaded", G.EVENT_OPTIONS, (v) => {
            api.snapshot();
            trig.event = v;
            api.mutated({ canvas: true });
          }),
        ),
      );
      sec.appendChild(
        switchRow("Enabled", trig.enabled !== false, (c) => {
          api.snapshot();
          trig.enabled = c;
          api.mutated({ canvas: true });
        }),
      );
      els.body.appendChild(sec);

      const filters = trig.filters || (trig.filters = {});
      const fsec = section("Filters");
      fsec.appendChild(
        field("Only providers", textInput((filters.providers || []).join(", "), "All providers", (v, commit) => {
          filters.providers = parseCsv(v, true);
          api.mutated({ snapshot: commit });
        })),
      );
      fsec.appendChild(
        field("Exclude providers", textInput((filters.exclude_providers || []).join(", "), "None", (v, commit) => {
          filters.exclude_providers = parseCsv(v, true);
          api.mutated({ snapshot: commit });
        })),
      );
      fsec.appendChild(
        field("Languages", textInput((filters.languages || []).join(", "), "All languages", (v, commit) => {
          filters.languages = parseCsv(v, true);
          api.mutated({ snapshot: commit });
        })),
      );
      const srow = h("div", "field-row");
      srow.appendChild(
        field("Min score", textInput(filters.min_score ?? "", "0", (v, commit) => {
          filters.min_score = v.trim() === "" ? null : parseInt(v, 10);
          api.mutated({ snapshot: commit });
        }, { type: "number", min: 0, max: 100 })),
      );
      srow.appendChild(
        field("Max score", textInput(filters.max_score ?? "", "100", (v, commit) => {
          filters.max_score = v.trim() === "" ? null : parseInt(v, 10);
          api.mutated({ snapshot: commit });
        }, { type: "number", min: 0, max: 100 })),
      );
      fsec.appendChild(srow);
      fsec.appendChild(
        switchRow("Skip generated subtitles", filters.skip_generated !== false, (c) => {
          api.snapshot();
          filters.skip_generated = c;
          api.mutated({});
        }),
      );
      fsec.appendChild(
        switchRow("Skip manual downloads", Boolean(filters.skip_manual), (c) => {
          api.snapshot();
          filters.skip_manual = c;
          api.mutated({});
        }),
      );
      fsec.appendChild(
        switchRow("Skip upgrades", Boolean(filters.skip_upgrade), (c) => {
          api.snapshot();
          filters.skip_upgrade = c;
          api.mutated({});
        }),
      );
      const brow = h("div", "field-row");
      brow.appendChild(
        field("Max per burst", textInput(trig.max_items_per_burst || 25, "25", (v, commit) => {
          const n = parseInt(v, 10);
          if (Number.isFinite(n) && n >= 1 && n <= 100) trig.max_items_per_burst = n;
          api.mutated({ snapshot: commit });
        }, { type: "number", min: 1, max: 100 })),
      );
      brow.appendChild(
        field("Cooldown (sec)", textInput(trig.cooldown_seconds || 0, "0", (v, commit) => {
          const n = parseInt(v, 10);
          if (Number.isFinite(n) && n >= 0 && n <= 86400) trig.cooldown_seconds = n;
          api.mutated({ snapshot: commit });
        }, { type: "number", min: 0, max: 86400 })),
      );
      fsec.appendChild(brow);
      els.body.appendChild(fsec);
    }

    const actions = h("div", "insp-footer-actions");
    const del = h("button", "btn btn-danger btn-sm", "Remove trigger");
    del.type = "button";
    del.addEventListener("click", () => api.deleteNode(key));
    actions.appendChild(del);
    els.body.appendChild(actions);
  }

  function renderStep(els, wf, step, errors, api) {
    const G = window.WFGraph;
    const meta = G.stepMeta(step);
    setHeader(els, step.label || step.id, meta.kindLabel, meta.icon, meta.color);
    renderErrors(els.body, errors);

    const basic = section("Step");
    basic.appendChild(
      field(
        "Label",
        textInput(step.label || "", "Step label", (val) => {
          step.label = val;
          els.title.textContent = val || step.id;
          api.mutated({ canvas: true });
        }),
      ),
    );
    basic.appendChild(
      field(
        "Step ID",
        textInput(step.id, "step_id", (val, commit) => {
          if (!commit) return;
          api.renameStep(step.id, val.trim());
        }, { mono: true }),
      ),
    );
    els.body.appendChild(basic);

    const target = step.target || (step.target = {});
    const params = step.params || (step.params = {});
    const cfg = section("Configuration");

    if (step.kind === "provider_search") {
      cfg.appendChild(
        field(
          "Providers",
          textInput((target.providers || ["all"]).join(", "), "all", (v, commit) => {
            const list = parseCsv(v, true);
            target.providers = list.length ? list : ["all"];
            api.mutated({ canvas: true, snapshot: commit });
          }),
          "Use all or comma-separated provider IDs.",
        ),
      );
      const row = h("div", "field-row");
      row.appendChild(
        field("Min score", textInput(target.min_score ?? "", "Any", (v, commit) => {
          if (v.trim() === "") delete target.min_score;
          else target.min_score = Number(v);
          api.mutated({ canvas: true, snapshot: commit });
        }, { type: "number", min: 0, max: 100 })),
      );
      row.appendChild(
        field("Target language", textInput(params.target_language || "", "$target_lang", (v, commit) => {
          if (!v.trim()) delete params.target_language;
          else params.target_language = v.trim();
          api.mutated({ canvas: true, snapshot: commit });
        })),
      );
      cfg.appendChild(row);
    } else if (step.kind === "transcriber") {
      cfg.appendChild(
        field(
          "Transcriber target",
          selectInput(target.plugin_id || "auto", [
            { value: "auto", label: "Auto (active transcriber)" },
            { value: "whisper", label: "Whisper" },
          ], (v) => {
            api.snapshot();
            target.plugin_id = v;
            api.mutated({ canvas: true });
          }),
        ),
      );
      cfg.appendChild(
        field(
          "Language (optional)",
          textInput(params.language || "", "$target_lang", (v, commit) => {
            if (!v.trim()) delete params.language;
            else params.language = v.trim();
            api.mutated({ snapshot: commit });
          }),
        ),
      );
    } else if (step.kind === "builtin_tool" && target.tool === "mods") {
      cfg.appendChild(
        field(
          "Enabled mods",
          checkGrid(G.MOD_OPTIONS, Array.isArray(params.mods) ? params.mods : [], (next) => {
            api.snapshot();
            params.mods = next;
            api.mutated({ canvas: true });
          }),
        ),
      );
    } else if (step.kind === "builtin_tool") {
      const desc =
        target.tool === "sync"
          ? "Aligns the active subtitle to the video track using your configured sync engine."
          : target.tool === "extract"
            ? "Extracts a matching embedded subtitle track from the media container."
            : "Runs optical character recognition on an embedded image subtitle track.";
      cfg.appendChild(h("div", "field-help", desc));
    } else if (step.kind === "post_processor") {
      cfg.appendChild(
        field(
          "Capability",
          textInput(target.capability || "subtitle.repair.v1", "subtitle.repair.v1", (v, commit) => {
            if (v.trim()) {
              target.capability = v.trim();
              delete target.plugin_id;
            } else {
              delete target.capability;
            }
            api.mutated({ canvas: true, snapshot: commit });
          }, { mono: true }),
        ),
      );
      cfg.appendChild(
        field(
          "Repair profile",
          selectInput(params.profile || "asr_cleanup", G.REPAIR_PROFILES, (v) => {
            api.snapshot();
            params.profile = v;
            api.mutated({ canvas: true });
          }),
        ),
      );
      cfg.appendChild(
        field(
          "Custom instructions (optional)",
          textareaInput(params.custom_instructions || "", "Glossary or style notes", (v) => {
            if (v.trim()) params.custom_instructions = v;
            else delete params.custom_instructions;
            api.mutated({});
          }, { rows: 2 }),
        ),
      );
    } else if (step.kind === "translator") {
      cfg.appendChild(
        field(
          "Connection ID (optional)",
          textInput(target.connection_id ?? "", "Default failover order", (v, commit) => {
            if (!v.trim()) {
              delete target.connection_id;
              target.engine = "default";
            } else {
              const n = parseInt(v, 10);
              if (Number.isFinite(n) && n > 0) target.connection_id = n;
            }
            api.mutated({ canvas: true, snapshot: commit });
          }, { type: "number", min: 1 }),
          "Leave blank to use AI Subtitle Translator's default order.",
        ),
      );
      const row = h("div", "field-row");
      row.appendChild(
        field("Source language", textInput(params.source_language || "", "auto", (v, commit) => {
          if (!v.trim()) delete params.source_language;
          else params.source_language = v.trim();
          api.mutated({ snapshot: commit });
        })),
      );
      row.appendChild(
        field("Target language", textInput(params.target_language || "$target_lang", "$target_lang", (v, commit) => {
          params.target_language = v.trim() || "$target_lang";
          api.mutated({ canvas: true, snapshot: commit });
        })),
      );
      cfg.appendChild(row);
      cfg.appendChild(
        switchRow(
          "Use Context Memory (when installed)",
          Boolean(params.use_context_memory),
          (checked) => {
            api.snapshot();
            if (checked) params.use_context_memory = true;
            else delete params.use_context_memory;
            api.mutated({});
          },
          "Injects Per-Title Context Memory when installed; falls back to standard translation otherwise.",
        ),
      );
    } else if (step.kind === "context_enrich") {
      const srcsText = Array.isArray(params.sources) ? params.sources.join(", ") : "";
      cfg.appendChild(
        field(
          "Sources (optional, comma-separated)",
          textInput(srcsText, "Auto (wikidata, tmdb or thesportsdb)", (v, commit) => {
            const list = v
              .split(",")
              .map((s) => s.trim().toLowerCase())
              .filter(Boolean);
            if (list.length) params.sources = list;
            else delete params.sources;
            api.mutated({ canvas: true, snapshot: commit });
          }),
          "Leave blank to pick structured sources automatically per media type.",
        ),
      );
      cfg.appendChild(
        field(
          "Skip if active entries >=",
          textInput(params.min_active_entries ?? 3, "3", (v, commit) => {
            const n = parseInt(v, 10);
            if (Number.isFinite(n) && n >= 1) params.min_active_entries = Math.min(100, n);
            else delete params.min_active_entries;
            api.mutated({ snapshot: commit });
          }, { type: "number", min: 1, max: 100 }),
          "Skips enrichment immediately when this title already has active Context Memory entries.",
        ),
      );
      cfg.appendChild(
        switchRow(
          "Include Wikipedia prose",
          Boolean(params.include_wikimedia_prose),
          (checked) => {
            api.snapshot();
            if (checked) params.include_wikimedia_prose = true;
            else delete params.include_wikimedia_prose;
            api.mutated({});
          },
        ),
      );
      cfg.appendChild(
        switchRow(
          "Force re-enrich",
          Boolean(params.force),
          (checked) => {
            api.snapshot();
            if (checked) params.force = true;
            else delete params.force;
            api.mutated({ canvas: true });
          },
          "Runs external enrichment even when the title already has active entries.",
        ),
      );
    }
    els.body.appendChild(cfg);

    const when = step.when || {};
    function updateWhen(k, val) {
      if (!step.when) step.when = {};
      if (val === undefined || val === null || val === false || (Array.isArray(val) && !val.length)) {
        delete step.when[k];
      } else {
        step.when[k] = val;
      }
      if (!Object.keys(step.when).length) delete step.when;
    }
    const cond = section("Run condition");
    cond.appendChild(
      switchRow("Only if source differs from target", Boolean(when.source_lang_ne_target), (c) => {
        api.snapshot();
        updateWhen("source_lang_ne_target", c ? true : undefined);
        api.mutated({ canvas: true });
      }),
    );
    cond.appendChild(
      switchRow("Only if target subtitle is missing", Boolean(when.target_missing), (c) => {
        api.snapshot();
        updateWhen("target_missing", c ? true : undefined);
        api.mutated({ canvas: true });
      }),
    );
    cond.appendChild(
      field("Source language in", textInput((when.source_lang_in || []).join(", "), "en, de", (v, commit) => {
        updateWhen("source_lang_in", parseCsv(v, true));
        api.mutated({ canvas: true, snapshot: commit });
      })),
    );
    cond.appendChild(
      field("Format in", checkGrid(["srt", "ass", "ssa", "vtt"], when.format_in || [], (next) => {
        api.snapshot();
        updateWhen("format_in", next);
        api.mutated({ canvas: true });
      })),
    );
    els.body.appendChild(cond);

    const errSec = section("Error handling");
    const errRow = h("div", "field-row");
    errRow.appendChild(
      field(
        "On error",
        selectInput(step.on_error || "fail", [
          { value: "fail", label: "Stop and fail" },
          { value: "skip", label: "Skip step" },
          { value: "fallback", label: "Run fallback step" },
        ], (v) => {
          api.snapshot();
          step.on_error = v;
          if (v !== "fallback") delete step.fallback_step_id;
          api.mutated({ canvas: true, inspector: true });
        }),
      ),
    );
    errRow.appendChild(
      field(
        "Timeout (sec)",
        textInput(step.timeout_seconds ?? "", "Default", (v, commit) => {
          if (!v.trim()) delete step.timeout_seconds;
          else {
            const n = parseInt(v, 10);
            if (Number.isFinite(n) && n > 0) step.timeout_seconds = n;
          }
          api.mutated({ snapshot: commit });
        }, { type: "number", min: 1, max: 86400 }),
      ),
    );
    errSec.appendChild(errRow);

    if (step.on_error === "fallback") {
      const others = (wf.steps || []).filter((o) => o.id !== step.id);
      const opts = [{ value: "", label: "Select fallback step..." }].concat(
        others.map((o) => ({ value: o.id, label: (o.label || o.id) + " (" + o.id + ")" })),
      );
      errSec.appendChild(
        field(
          "Fallback target",
          selectInput(step.fallback_step_id || "", opts, (v) => {
            if (!v) {
              api.snapshot();
              delete step.fallback_step_id;
              api.mutated({ canvas: true });
              return;
            }
            api.snapshot();
            const res = G.connectSteps(wf, step.id, "fallback", v);
            if (!res.ok) api.toast(res.error, "error");
            api.mutated({ canvas: true, inspector: true });
          }),
          "Or drag from the orange lower port on this node.",
        ),
      );
    }
    els.body.appendChild(errSec);

    const edges = G.computeStepEdges(wf);
    const incoming = edges.filter((e) => e.to === step.id);
    const outgoing = edges.filter((e) => e.from === step.id);
    const connSec = section("Connections");
    const list = h("div", "conn-list");
    const labelOf = (sid) => {
      const found = (wf.steps || []).find((s) => s.id === sid);
      return found ? (found.label || found.id) : sid;
    };
    if (!incoming.length && !outgoing.length) {
      list.appendChild(h("div", "field-help", "Drag from a right port to a left port to connect steps."));
    }
    for (const e of incoming) {
      const row = h("div", "conn-row");
      row.appendChild(h("span", "conn-row-text", "From " + labelOf(e.from) + (e.kind === "fallback" ? " (fallback)" : "")));
      const x = h("button", "icon-btn icon-btn-sm");
      x.type = "button";
      x.title = "Disconnect";
      x.appendChild(G.svgIcon("close", 13));
      x.addEventListener("click", () => {
        api.snapshot();
        G.disconnectEdge(wf, e);
        api.mutated({ canvas: true, inspector: true });
      });
      row.appendChild(x);
      list.appendChild(row);
    }
    for (const e of outgoing) {
      const row = h("div", "conn-row");
      row.appendChild(h("span", "conn-row-text", "To " + labelOf(e.to) + (e.kind === "fallback" ? " (fallback)" : "")));
      const x = h("button", "icon-btn icon-btn-sm");
      x.type = "button";
      x.title = "Disconnect";
      x.appendChild(G.svgIcon("close", 13));
      x.addEventListener("click", () => {
        api.snapshot();
        G.disconnectEdge(wf, e);
        api.mutated({ canvas: true, inspector: true });
      });
      row.appendChild(x);
      list.appendChild(row);
    }
    connSec.appendChild(list);
    els.body.appendChild(connSec);

    const actions = h("div", "insp-footer-actions");
    const dup = h("button", "btn btn-subtle btn-sm", "Duplicate");
    dup.type = "button";
    dup.addEventListener("click", () => api.duplicateStep(step.id));
    const del = h("button", "btn btn-danger btn-sm", "Delete");
    del.type = "button";
    del.addEventListener("click", () => api.deleteNode(step.id));
    actions.appendChild(dup);
    actions.appendChild(del);
    els.body.appendChild(actions);
  }

  function renderInspector(els, wf, selection, nodeErrors, api) {
    clear(els.body);
    if (!wf) {
      setHeader(els, "Workflow settings", "Create or select a workflow", "play", "var(--cat-entry)");
      els.body.appendChild(h("div", "field-help", "No workflow selected."));
      return;
    }
    const key = selection && selection.type === "node" ? selection.id : "entry";
    const errs = nodeErrors && nodeErrors[key] ? nodeErrors[key] : [];
    if (key === "entry") {
      renderEntry(els, wf, errs, api);
    } else if (key === "task") {
      renderTask(els, wf, errs, api);
    } else if (key.startsWith("trig:")) {
      renderTrigger(els, wf, Number(key.slice(5)), errs, api);
    } else {
      const step = (wf.steps || []).find((s) => s.id === key);
      if (step) renderStep(els, wf, step, errs, api);
      else renderEntry(els, wf, nodeErrors.entry || [], api);
    }
  }

  window.WFInspector = { renderInspector };
})();
