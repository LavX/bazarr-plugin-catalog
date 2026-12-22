"use strict";

(function () {
  const SVG_NS = "http://www.w3.org/2000/svg";
  const NODE_WIDTH = 236;
  const NODE_DEFAULT_HEIGHT = 78;
  const COL_GAP = 308;
  const ROW_GAP = 30;
  const GRID_SIZE = 16;
  const MAX_WORKFLOWS = 32;
  const MAX_STEPS = 12;
  const MAX_TRIGGERS = 8;
  const MAX_JSON_CHARS = 65536;
  const SLUG_RE = /^[a-z][a-z0-9_-]{1,63}$/;

  const ICONS = {
    play: "M6 4l13 8-13 8V4z",
    clock: "M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm0 5v5l3.5 2",
    bolt: "M13 2L4 14h6l-1 8 9-12h-6l1-8z",
    webhook: "M18 16.98h-5.99c-1.1 0-1.95.94-2.48 1.9A4 4 0 0 1 2 17c.01-.7.2-1.4.57-2m15.43 1.98a4 4 0 0 1-3.44 4.02m3.44-4.02a4 4 0 0 0-1.43-6.77m-4.57-1.23a4 4 0 1 1 3.84-2.88M12 12L8 6m0 0a2 2 0 1 0 0 .01",
    search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zm10 17-4.35-4.35",
    mic: "M12 3a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3zm7 9a7 7 0 0 1-14 0m7 7v3m-4 0h8",
    extract: "M12 3v12m0 0l-4-4m4 4l4-4M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2",
    sync: "M3 12a9 9 0 0 1 15.3-6.4L21 8m0-5v5h-5M21 12a9 9 0 0 1-15.3 6.4L3 16m0 5v-5h5",
    sliders: "M4 6h16M4 12h16M4 18h16M9 4v4M15 10v4M11 16v4",
    scan: "M4 8V6a2 2 0 0 1 2-2h2M16 4h2a2 2 0 0 1 2 2v2M20 16v2a2 2 0 0 1-2 2h-2M8 20H6a2 2 0 0 1-2-2v-2M7 12h10",
    sparkle: "M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3zm6.5 12.5l.8 2.2 2.2.8-2.2.8-.8 2.2-.8-2.2-2.2-.8 2.2-.8.8-2.2z",
    database: "M4 6c0 1.66 3.58 3 8 3s8-1.34 8-3-3.58-3-8-3-8 1.34-8 3zm0 0v6c0 1.66 3.58 3 8 3s8-1.34 8-3V6m-16 6v6c0 1.66 3.58 3 8 3s8-1.34 8-3v-6",
    translate: "M4 5h10M9 3v2m0 0c-.8 4.2-3 7.4-5.5 9.3M5.5 8.5c1.3 2 3.1 3.7 5.2 4.9M12.5 20l3.7-10 3.8 10m-6.3-3h5.1",
    plus: "M12 5v14M5 12h14",
    minus: "M5 12h14",
    close: "M6 6l12 12M18 6L6 18",
    chevron: "M6 9l6 6 6-6",
    sidebar: "M4 5a1 1 0 0 1 1-1h14a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5zm5-1v16",
    panelRight: "M4 5a1 1 0 0 1 1-1h14a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5zm11-1v16",
    undo: "M9 14L4 9l5-5M4 9h10.5a5.5 5.5 0 0 1 0 11H11",
    redo: "M15 14l5-5-5-5M20 9H9.5a5.5 5.5 0 0 0 0 11H13",
    fit: "M4 9V5h4M20 9V5h-4M4 15v4h4M20 15v4h-4",
    copy: "M9 9h10v10H9V9zM5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1",
    trash: "M4 7h16M10 11v6M14 11v6M6 7l1 13a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1l1-13M9 7V4h6v3",
  };

  function svgIcon(name, size) {
    const px = size || 16;
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("width", String(px));
    svg.setAttribute("height", String(px));
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.9");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", ICONS[name] || ICONS.sliders);
    svg.appendChild(path);
    return svg;
  }

  const MOD_OPTIONS = [
    { value: "common", label: "Common fixes" },
    { value: "remove_HI", label: "Remove HI tags" },
    { value: "remove_tags", label: "Remove style tags" },
    { value: "OCR_fixes", label: "OCR fixes" },
    { value: "fix_uppercase", label: "Fix uppercase" },
    { value: "reverse_rtl", label: "Reverse RTL" },
    { value: "add_color", label: "Add color" },
    { value: "change_frame_rate", label: "Change frame rate" },
    { value: "adjust_time", label: "Adjust times" },
    { value: "emoji", label: "Remove emoji" },
  ];

  const REPAIR_PROFILES = [
    { value: "asr_cleanup", label: "ASR cleanup" },
    { value: "whisper_hallucination", label: "Whisper hallucination cleanup" },
    { value: "formatting_timing", label: "Formatting and timing" },
    { value: "ocr_cleanup", label: "OCR cleanup" },
    { value: "comprehensive", label: "Comprehensive" },
    { value: "custom", label: "Custom" },
  ];

  const EVENT_OPTIONS = [
    { value: "subtitle_downloaded", label: "Subtitle downloaded", requiresExisting: true },
    { value: "subtitle_upgraded", label: "Subtitle upgraded", requiresExisting: true },
    { value: "media_imported", label: "Media imported", requiresExisting: false },
    { value: "subtitle_missing", label: "Subtitle missing", requiresExisting: false },
  ];

  const MEDIA_TYPES = ["episode", "movie", "sports", "source"];

  const PALETTE_GROUPS = [
    {
      title: "Triggers",
      items: [
        {
          type: "task",
          label: "Schedule",
          desc: "Cron, interval, or task",
          icon: "clock",
          color: "var(--cat-trigger)",
        },
        {
          type: "event",
          label: "Event",
          desc: "Run on download or import",
          icon: "bolt",
          color: "var(--cat-trigger)",
        },
        {
          type: "webhook",
          label: "Webhook",
          desc: "Inbound POST trigger",
          icon: "webhook",
          color: "var(--cat-trigger)",
        },
      ],
    },
    {
      title: "Acquire",
      items: [
        {
          type: "step",
          template: "provider_search",
          label: "Search providers",
          desc: "Fetch from enabled sources",
          icon: "search",
          color: "var(--cat-acquire)",
        },
        {
          type: "step",
          template: "transcriber",
          label: "Transcribe audio",
          desc: "Generate with Whisper",
          icon: "mic",
          color: "var(--cat-acquire)",
        },
        {
          type: "step",
          template: "extract",
          label: "Extract subtitle",
          desc: "Pull embedded track",
          icon: "extract",
          color: "var(--cat-acquire)",
        },
      ],
    },
    {
      title: "Transform",
      items: [
        {
          type: "step",
          template: "sync",
          label: "Sync subtitle",
          desc: "Align timing to video",
          icon: "sync",
          color: "var(--cat-transform)",
        },
        {
          type: "step",
          template: "mods",
          label: "Subtitle mods",
          desc: "Apply built-in fixes",
          icon: "sliders",
          color: "var(--cat-transform)",
        },
        {
          type: "step",
          template: "ocr",
          label: "OCR subtitle",
          desc: "Convert image track to text",
          icon: "scan",
          color: "var(--cat-transform)",
        },
      ],
    },
    {
      title: "AI and post-process",
      items: [
        {
          type: "step",
          template: "context_enrich",
          label: "Enrich Context Memory",
          desc: "Populate cast, rosters, and glossary",
          icon: "database",
          color: "var(--cat-ai)",
        },
        {
          type: "step",
          template: "ai_repair",
          label: "AI repair",
          desc: "Clean text and timing",
          icon: "sparkle",
          color: "var(--cat-ai)",
        },
        {
          type: "step",
          template: "translator",
          label: "Translate",
          desc: "Translate to target language",
          icon: "translate",
          color: "var(--cat-ai)",
        },
      ],
    },
  ];

  const PRESET_LIST = [
    {
      id: "transcribe_repair_translate",
      name: "Transcribe, Repair, and Translate",
      description: "Transcribe audio, run AI repair on the transcript, then translate when the target language differs.",
    },
    {
      id: "sync_repair",
      name: "Sync and Repair",
      description: "Synchronize an existing subtitle to the video, then run formatting and timing repair.",
    },
    {
      id: "repair_translate",
      name: "Repair and Translate",
      description: "Clean up an existing subtitle with AI repair, then translate when the target language differs.",
    },
    {
      id: "search_repair",
      name: "Search and Repair",
      description: "Search regular providers, fall back to transcription if none match, then run AI repair.",
    },
  ];

  function clone(value) {
    return JSON.parse(JSON.stringify(value));
  }

  function slugify(raw, fallback) {
    const cleaned = String(raw || "")
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9_-]+/g, "_")
      .replace(/^[^a-z]+/, "")
      .slice(0, 56);
    if (cleaned.length >= 2) return cleaned;
    return fallback || "item";
  }

  function uniqueSlug(base, usedSet) {
    const root = slugify(base, "step");
    if (!usedSet.has(root)) return root;
    let n = 2;
    while (usedSet.has(root + "_" + n)) n += 1;
    return root + "_" + n;
  }

  function createStepFromTemplate(template, existingSteps) {
    const used = new Set((existingSteps || []).map((s) => s.id));
    if (template === "provider_search") {
      return {
        id: uniqueSlug("search", used),
        label: "Search providers",
        kind: "provider_search",
        target: { providers: ["all"] },
        params: {},
        on_error: "fail",
      };
    }
    if (template === "transcriber") {
      return {
        id: uniqueSlug("transcribe", used),
        label: "Transcribe audio",
        kind: "transcriber",
        target: { plugin_id: "auto" },
        params: {},
        on_error: "fail",
      };
    }
    if (template === "extract") {
      return {
        id: uniqueSlug("extract", used),
        label: "Extract subtitle",
        kind: "builtin_tool",
        target: { tool: "extract" },
        params: {},
        on_error: "fail",
      };
    }
    if (template === "sync") {
      return {
        id: uniqueSlug("sync", used),
        label: "Sync subtitle",
        kind: "builtin_tool",
        target: { tool: "sync" },
        params: {},
        on_error: "fail",
      };
    }
    if (template === "mods") {
      return {
        id: uniqueSlug("mods", used),
        label: "Subtitle mods",
        kind: "builtin_tool",
        target: { tool: "mods" },
        params: { mods: ["common"] },
        on_error: "fail",
      };
    }
    if (template === "ocr") {
      return {
        id: uniqueSlug("ocr", used),
        label: "OCR subtitle",
        kind: "builtin_tool",
        target: { tool: "ocr" },
        params: {},
        on_error: "fail",
      };
    }
    if (template === "context_enrich") {
      return {
        id: uniqueSlug("enrich", used),
        label: "Enrich Context Memory",
        kind: "context_enrich",
        target: { capability: "context_memory.v1" },
        params: { min_active_entries: 3, force: false },
        on_error: "skip",
      };
    }
    if (template === "ai_repair") {
      return {
        id: uniqueSlug("repair", used),
        label: "AI repair",
        kind: "post_processor",
        target: { capability: "subtitle.repair.v1" },
        params: { profile: "asr_cleanup" },
        on_error: "fail",
      };
    }
    return {
      id: uniqueSlug("translate", used),
      label: "Translate subtitle",
      kind: "translator",
      target: { engine: "default" },
      params: { target_language: "$target_lang", use_context_memory: true },
      when: { source_lang_ne_target: true },
      on_error: "fail",
    };
  }

  function createBlankWorkflow(existingWorkflows) {
    const used = new Set((existingWorkflows || []).map((w) => w.id));
    const id = uniqueSlug("new_workflow", used);
    return {
      id,
      name: "New workflow",
      description: "",
      enabled: true,
      modes: ["manual"],
      allow_upgrades: false,
      max_duration_seconds: 1800,
      match: {
        media_types: ["episode", "movie", "sports", "source"],
        target_languages: ["*"],
        hi: "any",
        forced: "any",
        requires_existing_subtitle: true,
      },
      triggers: [],
      steps: [createStepFromTemplate("mods", [])],
    };
  }

  function stepMeta(step) {
    if (!step) return { kindLabel: "Step", icon: "sliders", color: "var(--cat-transform)" };
    if (step.kind === "provider_search") {
      return { kindLabel: "Search providers", icon: "search", color: "var(--cat-acquire)" };
    }
    if (step.kind === "transcriber") {
      return { kindLabel: "Transcribe audio", icon: "mic", color: "var(--cat-acquire)" };
    }
    if (step.kind === "post_processor") {
      return { kindLabel: "Post-processor", icon: "sparkle", color: "var(--cat-ai)" };
    }
    if (step.kind === "translator") {
      return { kindLabel: "Translator", icon: "translate", color: "var(--cat-ai)" };
    }
    if (step.kind === "context_enrich") {
      return { kindLabel: "Context Memory", icon: "database", color: "var(--cat-ai)" };
    }
    if (step.kind === "builtin_tool") {
      const tool = (step.target && step.target.tool) || "mods";
      if (tool === "sync") return { kindLabel: "Sync tool", icon: "sync", color: "var(--cat-transform)" };
      if (tool === "extract") return { kindLabel: "Extract tool", icon: "extract", color: "var(--cat-acquire)" };
      if (tool === "ocr") return { kindLabel: "OCR tool", icon: "scan", color: "var(--cat-transform)" };
      return { kindLabel: "Subtitle mods", icon: "sliders", color: "var(--cat-transform)" };
    }
    return { kindLabel: String(step.kind || "Step"), icon: "sliders", color: "var(--cat-transform)" };
  }

  function stepSummary(step) {
    const parts = [];
    const target = step.target || {};
    const params = step.params || {};
    if (step.kind === "builtin_tool" && target.tool === "mods") {
      const mods = Array.isArray(params.mods) ? params.mods : [];
      parts.push(mods.length ? mods.slice(0, 2).join(", ") + (mods.length > 2 ? " +" + (mods.length - 2) : "") : "No mods selected");
    } else if (step.kind === "post_processor") {
      const prof = params.profile || "default";
      const found = REPAIR_PROFILES.find((p) => p.value === prof);
      parts.push(found ? found.label : prof);
    } else if (step.kind === "provider_search") {
      const provs = Array.isArray(target.providers) && target.providers.length ? target.providers : ["all"];
      parts.push(provs.includes("all") ? "All providers" : provs.slice(0, 2).join(", "));
      if (target.min_score != null && target.min_score !== "") {
        parts.push("min " + target.min_score);
      }
    } else if (step.kind === "translator") {
      if (target.connection_id) parts.push("Connection " + target.connection_id);
      else parts.push("Default engine");
      if (params.target_language && params.target_language !== "$target_lang") {
        parts.push("to " + params.target_language);
      }
    } else if (step.kind === "context_enrich") {
      const srcs = Array.isArray(params.sources) && params.sources.length ? params.sources : null;
      parts.push(srcs ? srcs.slice(0, 2).join(", ") : "Auto sources");
      if (params.force) parts.push("force");
    } else if (step.kind === "transcriber") {
      parts.push(target.plugin_id && target.plugin_id !== "auto" ? target.plugin_id : "Auto transcriber");
    } else if (step.kind === "builtin_tool") {
      if (target.tool === "sync") parts.push("Match video audio");
      else if (target.tool === "extract") parts.push("Embedded stream");
      else if (target.tool === "ocr") parts.push("Image to text");
    }
    if (step.when && Object.keys(step.when).length > 0) {
      if (step.when.source_lang_ne_target) parts.push("if lang differs");
      else parts.push("conditional");
    }
    if (step.on_error === "skip") parts.push("skip on error");
    return parts.join(", ");
  }

  function taskSummary(task) {
    if (!task) return "";
    const sched = task.schedule || { type: "manual" };
    let when = "Manual task";
    if (sched.type === "cron") when = sched.expression || "Cron";
    else if (sched.type === "interval") {
      if (sched.days) when = "Every " + sched.days + (sched.days === 1 ? " day" : " days");
      else if (sched.hours) when = "Every " + sched.hours + (sched.hours === 1 ? " hour" : " hours");
      else when = "Every " + (sched.minutes || 60) + " min";
    }
    return task.enabled ? when : when + " (paused)";
  }

  function entrySummary(wf) {
    const modes = Array.isArray(wf.modes) ? wf.modes : ["manual"];
    const parts = [];
    if (modes.includes("manual")) parts.push("Manual");
    if (modes.includes("provider")) parts.push("Fallback");
    if (!parts.length) parts.push("Triggers only");
    if (wf.match && wf.match.requires_existing_subtitle) parts.push("existing sub");
    return parts.join(", ");
  }

  function workflowMeta(wf) {
    const steps = Array.isArray(wf.steps) ? wf.steps.length : 0;
    const parts = [steps === 1 ? "1 step" : steps + " steps"];
    if (wf.task && wf.task.enabled) {
      const t = wf.task.schedule && wf.task.schedule.type;
      parts.push(t === "cron" ? "cron" : t === "interval" ? "interval" : "task");
    }
    if (Array.isArray(wf.modes) && wf.modes.includes("provider")) parts.push("fallback");
    if (wf.enabled === false) parts.push("disabled");
    return parts.join(", ");
  }

  function getFallbackTargets(wf) {
    const steps = Array.isArray(wf.steps) ? wf.steps : [];
    const ids = new Set(steps.map((s) => s.id));
    const out = new Set();
    for (const s of steps) {
      if (s.on_error === "fallback" && s.fallback_step_id && ids.has(s.fallback_step_id)) {
        out.add(s.fallback_step_id);
      }
    }
    return out;
  }

  function computeStepEdges(wf) {
    const steps = Array.isArray(wf.steps) ? wf.steps : [];
    const ids = new Set(steps.map((s) => s.id));
    const fallbackTargets = getFallbackTargets(wf);
    const edges = [];
    const seen = new Set();
    let prevPrimary = null;

    function add(from, to, kind) {
      const key = kind + ":" + from + "->" + to;
      if (seen.has(key) || !ids.has(from) || !ids.has(to)) return;
      seen.add(key);
      edges.push({ id: key, from, to, kind });
    }

    for (const step of steps) {
      if (Array.isArray(step.depends_on)) {
        for (const dep of step.depends_on) {
          add(dep, step.id, "primary");
        }
      } else if (!fallbackTargets.has(step.id)) {
        if (prevPrimary !== null) {
          add(prevPrimary, step.id, "primary");
        }
      }
      if (!fallbackTargets.has(step.id)) {
        prevPrimary = step.id;
      }
      if (step.on_error === "fallback" && step.fallback_step_id && ids.has(step.fallback_step_id)) {
        add(step.id, step.fallback_step_id, "fallback");
      }
    }
    return edges;
  }

  function computeAllEdges(wf) {
    const stepEdges = computeStepEdges(wf);
    const hasIncoming = new Set(stepEdges.map((e) => e.to));
    const steps = Array.isArray(wf.steps) ? wf.steps : [];
    const roots = steps.filter((s) => !hasIncoming.has(s.id)).map((s) => s.id);
    const edges = [];
    const triggerKeys = ["entry"];
    if (wf.task) triggerKeys.push("task");
    const trigs = Array.isArray(wf.triggers) ? wf.triggers : [];
    for (let i = 0; i < trigs.length; i += 1) {
      triggerKeys.push("trig:" + i);
    }
    for (const tk of triggerKeys) {
      for (const root of roots) {
        edges.push({ id: "trigger:" + tk + "->" + root, from: tk, to: root, kind: "trigger" });
      }
    }
    return edges.concat(stepEdges);
  }

  function materializeDependsOn(wf) {
    const steps = Array.isArray(wf.steps) ? wf.steps : [];
    const fallbackTargets = getFallbackTargets(wf);
    const ids = new Set(steps.map((s) => s.id));
    let prevPrimary = null;
    for (const step of steps) {
      if (Array.isArray(step.depends_on)) {
        step.depends_on = step.depends_on.filter((d, i, arr) => ids.has(d) && arr.indexOf(d) === i);
      } else if (!fallbackTargets.has(step.id)) {
        step.depends_on = prevPrimary !== null ? [prevPrimary] : [];
      } else {
        step.depends_on = [];
      }
      if (!fallbackTargets.has(step.id)) {
        prevPrimary = step.id;
      }
    }
  }

  function wouldCreateCycle(wf, fromId, toId) {
    if (fromId === toId) return true;
    const edges = computeStepEdges(wf);
    const adj = new Map();
    for (const e of edges) {
      if (!adj.has(e.from)) adj.set(e.from, []);
      adj.get(e.from).push(e.to);
    }
    const queue = [toId];
    const visited = new Set([toId]);
    while (queue.length) {
      const cur = queue.shift();
      if (cur === fromId) return true;
      for (const nxt of adj.get(cur) || []) {
        if (!visited.has(nxt)) {
          visited.add(nxt);
          queue.push(nxt);
        }
      }
    }
    return false;
  }

  function connectSteps(wf, fromId, port, toId) {
    if (fromId === toId) return { ok: false, error: "A step cannot connect to itself." };
    const steps = wf.steps || [];
    const from = steps.find((s) => s.id === fromId);
    const to = steps.find((s) => s.id === toId);
    if (!from || !to) return { ok: false, error: "Target step was not found." };
    if (wouldCreateCycle(wf, fromId, toId)) {
      return { ok: false, error: "Connection would create a cycle." };
    }
    materializeDependsOn(wf);
    if (port === "fallback") {
      from.on_error = "fallback";
      from.fallback_step_id = toId;
      to.depends_on = (to.depends_on || []).filter((d) => d !== fromId);
      return { ok: true };
    }
    if (!to.depends_on.includes(fromId)) {
      to.depends_on.push(fromId);
    }
    if (from.on_error === "fallback" && from.fallback_step_id === toId) {
      from.on_error = "fail";
      delete from.fallback_step_id;
    }
    return { ok: true };
  }

  function disconnectEdge(wf, edge) {
    if (!edge || edge.kind === "trigger") return false;
    materializeDependsOn(wf);
    if (edge.kind === "primary") {
      const to = (wf.steps || []).find((s) => s.id === edge.to);
      if (!to) return false;
      to.depends_on = (to.depends_on || []).filter((d) => d !== edge.from);
      return true;
    }
    if (edge.kind === "fallback") {
      const from = (wf.steps || []).find((s) => s.id === edge.from);
      if (!from) return false;
      from.on_error = "fail";
      delete from.fallback_step_id;
      return true;
    }
    return false;
  }

  function computeAutoLayout(wf) {
    const positions = {};
    const triggerKeys = ["entry"];
    if (wf.task) triggerKeys.push("task");
    const trigs = Array.isArray(wf.triggers) ? wf.triggers : [];
    for (let i = 0; i < trigs.length; i += 1) triggerKeys.push("trig:" + i);

    const steps = Array.isArray(wf.steps) ? wf.steps : [];
    const edges = computeStepEdges(wf);
    const col = new Map();
    const fallbackTargets = getFallbackTargets(wf);
    for (const s of steps) col.set(s.id, 1);

    for (let pass = 0; pass < steps.length + 1; pass += 1) {
      let changed = false;
      for (const e of edges) {
        const nextCol = (col.get(e.from) || 1) + 1;
        if (nextCol > (col.get(e.to) || 1)) {
          col.set(e.to, nextCol);
          changed = true;
        }
      }
      if (!changed) break;
    }

    const columns = new Map();
    columns.set(0, triggerKeys);
    for (const s of steps) {
      const c = col.get(s.id) || 1;
      if (!columns.has(c)) columns.set(c, []);
      columns.get(c).push(s.id);
    }

    const colKeys = Array.from(columns.keys()).sort((a, b) => a - b);
    let maxHeight = 0;
    const colHeights = new Map();
    for (const c of colKeys) {
      const items = columns.get(c);
      if (c > 0) {
        items.sort((a, b) => {
          const fa = fallbackTargets.has(a) ? 1 : 0;
          const fb = fallbackTargets.has(b) ? 1 : 0;
          if (fa !== fb) return fa - fb;
          return steps.findIndex((s) => s.id === a) - steps.findIndex((s) => s.id === b);
        });
      }
      const h = items.length * NODE_DEFAULT_HEIGHT + Math.max(0, items.length - 1) * ROW_GAP;
      colHeights.set(c, h);
      if (h > maxHeight) maxHeight = h;
    }

    const centerY = 80 + maxHeight / 2;
    for (const c of colKeys) {
      const items = columns.get(c);
      const h = colHeights.get(c);
      let y = centerY - h / 2;
      const x = 60 + c * COL_GAP;
      for (const key of items) {
        positions[key] = { x: Math.round(x), y: Math.round(y) };
        y += NODE_DEFAULT_HEIGHT + ROW_GAP;
      }
    }
    return positions;
  }

  function ensurePositions(wf, force) {
    const auto = computeAutoLayout(wf);
    if (force) {
      return auto;
    }
    const saved = wf.layout && wf.layout.nodes ? wf.layout.nodes : {};
    const out = {};
    for (const key of Object.keys(auto)) {
      const pos = saved[key];
      if (pos && typeof pos.x === "number" && typeof pos.y === "number" && Number.isFinite(pos.x) && Number.isFinite(pos.y)) {
        out[key] = { x: pos.x, y: pos.y };
      } else {
        out[key] = auto[key];
      }
    }
    return out;
  }

  function writePositions(wf, positions) {
    if (!wf.layout || typeof wf.layout !== "object") {
      wf.layout = {};
    }
    const clean = {};
    for (const key of Object.keys(positions)) {
      const p = positions[key];
      clean[key] = { x: Math.round(p.x * 10) / 10, y: Math.round(p.y * 10) / 10 };
    }
    wf.layout.nodes = clean;
  }

  function bezierPath(x1, y1, x2, y2) {
    const dx = Math.abs(x2 - x1);
    const offset = Math.max(48, Math.min(180, dx * 0.48 + (x2 < x1 ? 60 : 0)));
    const cx1 = x1 + offset;
    const cy1 = y1;
    const cx2 = x2 - offset;
    const cy2 = y2;
    const mx = 0.125 * x1 + 0.375 * cx1 + 0.375 * cx2 + 0.125 * x2;
    const my = 0.125 * y1 + 0.375 * cy1 + 0.375 * cy2 + 0.125 * y2;
    return {
      d: "M " + x1 + " " + y1 + " C " + cx1 + " " + cy1 + ", " + cx2 + " " + cy2 + ", " + x2 + " " + y2,
      mx,
      my,
    };
  }

  function validateWorkflowLocal(wf) {
    const nodeErrors = {};
    function add(key, msg) {
      if (!nodeErrors[key]) nodeErrors[key] = [];
      nodeErrors[key].push(msg);
    }
    if (!wf.id || !SLUG_RE.test(wf.id)) add("entry", "Workflow ID must start with a letter and use 2 to 64 lowercase characters.");
    if (!wf.name || !String(wf.name).trim()) add("entry", "Workflow name is required.");
    const steps = Array.isArray(wf.steps) ? wf.steps : [];
    if (!steps.length) add("entry", "Add at least one step.");
    if (steps.length > MAX_STEPS) add("entry", "Maximum " + MAX_STEPS + " steps per workflow.");

    const reqExisting = Boolean(wf.match && wf.match.requires_existing_subtitle);
    if (wf.task && wf.task.scope === "missing_subtitles" && reqExisting) {
      add("task", "Scope cannot be missing subtitles when an existing subtitle is required.");
    }
    if (wf.task && wf.task.enabled && wf.task.schedule && wf.task.schedule.type === "cron") {
      const expr = String(wf.task.schedule.expression || "").trim();
      if (expr.split(/\s+/).length !== 5) add("task", "Cron expression must have exactly 5 fields.");
    }
    const trigs = Array.isArray(wf.triggers) ? wf.triggers : [];
    for (let i = 0; i < trigs.length; i += 1) {
      const tr = trigs[i];
      if (tr.type === "event" && (tr.event === "subtitle_downloaded" || tr.event === "subtitle_upgraded") && !reqExisting) {
        add("trig:" + i, "This event requires an existing subtitle on the workflow entry.");
      }
      if (tr.type === "webhook" && tr.id && !SLUG_RE.test(tr.id)) {
        add("trig:" + i, "Webhook ID must match lowercase slug rules.");
      }
    }
    const seen = new Set();
    for (const s of steps) {
      if (!s.id || !SLUG_RE.test(s.id)) add(s.id || "entry", "Step ID must be a valid lowercase slug.");
      if (seen.has(s.id)) add(s.id, "Duplicate step ID.");
      seen.add(s.id);
      if (s.on_error === "fallback" && (!s.fallback_step_id || !steps.some((o) => o.id === s.fallback_step_id))) {
        add(s.id, "Choose or wire a fallback step.");
      }
      if (s.kind === "builtin_tool" && s.target && s.target.tool === "mods") {
        if (!s.params || !Array.isArray(s.params.mods) || !s.params.mods.length) {
          add(s.id, "Pick at least one subtitle mod.");
        }
      }
    }
    return nodeErrors;
  }

  function mapServerErrorsToWorkflows(errors, workflows) {
    const out = workflows.map(() => ({}));
    for (const raw of errors || []) {
      const text = String(raw || "");
      const m = /^workflows\[(\d+)\](?:\.([^\s:]+))?/.exec(text);
      if (!m) continue;
      const idx = Number(m[1]);
      if (!out[idx]) continue;
      const rest = m[2] || "";
      let key = "entry";
      if (rest.startsWith("task")) key = "task";
      else if (rest.startsWith("triggers[")) {
        const tm = /triggers\[(\d+)\]/.exec(rest);
        if (tm) key = "trig:" + tm[1];
      } else if (rest.startsWith("steps[")) {
        const sm = /steps\[(\d+)\]/.exec(rest);
        const step = sm && workflows[idx].steps && workflows[idx].steps[Number(sm[1])];
        if (step && step.id) key = step.id;
      } else if (rest.startsWith("steps.")) {
        const sid = rest.slice(6).split(".")[0];
        if (workflows[idx].steps && workflows[idx].steps.some((s) => s.id === sid)) key = sid;
      }
      if (!out[idx][key]) out[idx][key] = [];
      out[idx][key].push(text);
    }
    return out;
  }

  window.WFGraph = {
    NODE_WIDTH,
    NODE_DEFAULT_HEIGHT,
    COL_GAP,
    ROW_GAP,
    GRID_SIZE,
    MAX_WORKFLOWS,
    MAX_STEPS,
    MAX_TRIGGERS,
    MAX_JSON_CHARS,
    SLUG_RE,
    MOD_OPTIONS,
    REPAIR_PROFILES,
    EVENT_OPTIONS,
    MEDIA_TYPES,
    PALETTE_GROUPS,
    PRESET_LIST,
    svgIcon,
    clone,
    slugify,
    uniqueSlug,
    createStepFromTemplate,
    createBlankWorkflow,
    stepMeta,
    stepSummary,
    taskSummary,
    entrySummary,
    workflowMeta,
    getFallbackTargets,
    computeStepEdges,
    computeAllEdges,
    materializeDependsOn,
    connectSteps,
    disconnectEdge,
    computeAutoLayout,
    ensurePositions,
    writePositions,
    bezierPath,
    validateWorkflowLocal,
    mapServerErrorsToWorkflows,
  };
})();
