"use strict";

(function () {
  const G = window.WFGraph;
  const I = window.WFInspector;

  const state = {
    initialized: false,
    config: {},
    secretsConfigured: {},
    workflows: [],
    activeIndex: -1,
    positions: {},
    viewport: { x: 0, y: 0, zoom: 1 },
    selection: null, // { type: "node"|"edge", id: string }
    snap: true,
    dirty: false,
    saving: false,
    paletteOpen: true,
    inspectorOpen: true,
    serverErrors: [],
    undoStack: [],
    redoStack: [],
    rpcSeq: 0,
    pendingRpc: Object.create(null),
    hostPort: null,
    readySent: false,
    toastTimer: null,
    quickAddFor: null,
    spaceDown: false,
  };

  const dom = {};
  const nodeEls = new Map();
  const edgeEls = new Map(); // id -> { path, hit, control, edge }

  function byId(id) {
    return document.getElementById(id);
  }

  function h(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function activeWorkflow() {
    if (state.activeIndex < 0 || state.activeIndex >= state.workflows.length) return null;
    return state.workflows[state.activeIndex];
  }

  function postToHost(msg) {
    if (state.hostPort) {
      state.hostPort.postMessage(msg);
      return;
    }
    window.parent.postMessage(msg, "*");
  }

  const HOST_RPC_TIMEOUT_MS = 60000;

  function callHost(msg, timeoutMs) {
    const limit = typeof timeoutMs === "number" && timeoutMs > 0 ? timeoutMs : HOST_RPC_TIMEOUT_MS;
    return new Promise((resolve, reject) => {
      state.rpcSeq += 1;
      const id = "wfrpc_" + state.rpcSeq;
      const timer = setTimeout(() => {
        const pending = state.pendingRpc[id];
        if (!pending) return;
        delete state.pendingRpc[id];
        reject(new Error("Host request timed out."));
      }, limit);
      state.pendingRpc[id] = {
        resolve(value) {
          clearTimeout(timer);
          resolve(value);
        },
        reject(err) {
          clearTimeout(timer);
          reject(err);
        },
      };
      try {
        postToHost(Object.assign({}, msg, { id }));
      } catch (err) {
        clearTimeout(timer);
        delete state.pendingRpc[id];
        reject(err);
      }
    });
  }

  function applyTheme(theme) {
    if (!theme || typeof theme !== "object") return;
    if (theme.colorScheme === "light" || theme.colorScheme === "dark") {
      document.documentElement.setAttribute("data-color-scheme", theme.colorScheme);
    }
    if (theme.vars && typeof theme.vars === "object") {
      for (const key of Object.keys(theme.vars)) {
        const val = theme.vars[key];
        if (key.startsWith("--") && typeof val === "string" && val.length <= 160) {
          document.documentElement.style.setProperty(key, val);
        }
      }
    }
  }

  function showToast(message, level) {
    if (state.toastTimer) clearTimeout(state.toastTimer);
    dom.toast.textContent = String(message || "");
    dom.toast.className = "toast" + (level ? " " + level : "");
    state.toastTimer = setTimeout(() => {
      dom.toast.classList.add("hidden");
    }, 3200);
  }

  function copyText(text, successMsg) {
    const done = () => showToast(successMsg || "Copied.", "success");
    const fallback = () => {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      let ok = false;
      try {
        ok = document.execCommand("copy");
      } catch (_err) {
        ok = false;
      }
      document.body.removeChild(ta);
      if (ok) done();
      else showToast("Select and copy the text manually.", "error");
    };
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).then(done, fallback);
    } else {
      fallback();
    }
  }

  function setDirty(flag) {
    if (state.dirty !== flag) {
      state.dirty = flag;
      postToHost({ type: "bazarr:plugin-dirty", dirty: flag });
    }
    updateSaveStatus();
  }

  function updateSaveStatus(errorText) {
    if (state.saving) {
      dom.saveStatus.textContent = "Saving...";
      dom.saveStatus.className = "save-status";
      return;
    }
    if (errorText) {
      dom.saveStatus.textContent = errorText;
      dom.saveStatus.className = "save-status error";
      return;
    }
    if (state.dirty) {
      dom.saveStatus.textContent = "Unsaved changes";
      dom.saveStatus.className = "save-status dirty";
    } else {
      dom.saveStatus.textContent = "Saved";
      dom.saveStatus.className = "save-status";
    }
  }

  function pushSnapshot() {
    const snap = JSON.stringify({
      workflows: state.workflows,
      activeIndex: state.activeIndex,
    });
    if (state.undoStack.length && state.undoStack[state.undoStack.length - 1] === snap) {
      return;
    }
    state.undoStack.push(snap);
    if (state.undoStack.length > 40) state.undoStack.shift();
    state.redoStack = [];
    updateHistoryButtons();
  }

  function restoreSnapshot(raw) {
    const parsed = JSON.parse(raw);
    state.workflows = parsed.workflows || [];
    state.activeIndex = Math.min(parsed.activeIndex, state.workflows.length - 1);
    const wf = activeWorkflow();
    state.positions = wf ? G.ensurePositions(wf, false) : {};
    state.selection = wf ? { type: "node", id: "entry" } : null;
    state.serverErrors = [];
    setDirty(true);
    renderAll();
    updateHistoryButtons();
  }

  function undo() {
    if (!state.undoStack.length) return;
    state.redoStack.push(JSON.stringify({ workflows: state.workflows, activeIndex: state.activeIndex }));
    restoreSnapshot(state.undoStack.pop());
  }

  function redo() {
    if (!state.redoStack.length) return;
    state.undoStack.push(JSON.stringify({ workflows: state.workflows, activeIndex: state.activeIndex }));
    restoreSnapshot(state.redoStack.pop());
  }

  function updateHistoryButtons() {
    dom.btnUndo.disabled = state.undoStack.length === 0;
    dom.btnRedo.disabled = state.redoStack.length === 0;
  }

  function currentConfigWithDraft() {
    const next = Object.assign({}, state.config);
    next.workflows_json = JSON.stringify(state.workflows, null, 2);
    return next;
  }

  function mergedNodeErrors(wfIndex) {
    const wf = state.workflows[wfIndex];
    if (!wf) return {};
    const local = G.validateWorkflowLocal(wf);
    const srv = state.serverErrors[wfIndex] || {};
    const out = {};
    for (const k of new Set(Object.keys(local).concat(Object.keys(srv)))) {
      out[k] = (local[k] || []).concat(srv[k] || []);
    }
    return out;
  }

  function updateViewportTransform() {
    const vp = state.viewport;
    dom.canvasViewport.style.transform =
      "translate(" + vp.x.toFixed(1) + "px, " + vp.y.toFixed(1) + "px) scale(" + vp.zoom.toFixed(4) + ")";
    const step = Math.max(8, 20 * vp.zoom);
    dom.canvasStage.style.backgroundSize = step.toFixed(2) + "px " + step.toFixed(2) + "px";
    dom.canvasStage.style.backgroundPosition = vp.x.toFixed(1) + "px " + vp.y.toFixed(1) + "px";
    dom.btnZoomReset.textContent = Math.round(vp.zoom * 100) + "%";
  }

  function clientToWorld(clientX, clientY) {
    const rect = dom.canvasStage.getBoundingClientRect();
    return {
      x: (clientX - rect.left - state.viewport.x) / state.viewport.zoom,
      y: (clientY - rect.top - state.viewport.y) / state.viewport.zoom,
    };
  }

  function snapCoord(v) {
    if (!state.snap) return Math.round(v);
    return Math.round(v / G.GRID_SIZE) * G.GRID_SIZE;
  }

  function fitView() {
    const keys = Object.keys(state.positions);
    const rect = dom.canvasStage.getBoundingClientRect();
    if (!keys.length || rect.width < 40 || rect.height < 40) {
      state.viewport = { x: 40, y: 40, zoom: 1 };
      updateViewportTransform();
      return;
    }
    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    for (const k of keys) {
      const p = state.positions[k];
      const el = nodeEls.get(k);
      const w = el ? el.offsetWidth || G.NODE_WIDTH : G.NODE_WIDTH;
      const ht = el ? el.offsetHeight || G.NODE_DEFAULT_HEIGHT : G.NODE_DEFAULT_HEIGHT;
      if (p.x < minX) minX = p.x;
      if (p.y < minY) minY = p.y;
      if (p.x + w > maxX) maxX = p.x + w;
      if (p.y + ht > maxY) maxY = p.y + ht;
    }
    const padX = 44;
    const padTop = 64;
    const padBottom = 88;
    const availW = Math.max(120, rect.width - padX * 2);
    const availH = Math.max(120, rect.height - padTop - padBottom);
    const bw = Math.max(1, maxX - minX);
    const bh = Math.max(1, maxY - minY);
    const zoom = Math.max(0.35, Math.min(1.05, Math.min(availW / bw, availH / bh)));
    state.viewport = {
      x: padX + (availW - bw * zoom) / 2 - minX * zoom,
      y: padTop + (availH - bh * zoom) / 2 - minY * zoom,
      zoom,
    };
    updateViewportTransform();
  }

  function zoomAt(factor, clientX, clientY) {
    const rect = dom.canvasStage.getBoundingClientRect();
    const px = clientX - rect.left;
    const py = clientY - rect.top;
    const oldZoom = state.viewport.zoom;
    const nextZoom = Math.max(0.3, Math.min(1.8, oldZoom * factor));
    const ratio = nextZoom / oldZoom;
    state.viewport.x = px - (px - state.viewport.x) * ratio;
    state.viewport.y = py - (py - state.viewport.y) * ratio;
    state.viewport.zoom = nextZoom;
    updateViewportTransform();
  }

  function portCoords(nodeKey, port) {
    const p = state.positions[nodeKey] || { x: 0, y: 0 };
    const el = nodeEls.get(nodeKey);
    const w = el ? el.offsetWidth || G.NODE_WIDTH : G.NODE_WIDTH;
    const ht = el ? el.offsetHeight || G.NODE_DEFAULT_HEIGHT : G.NODE_DEFAULT_HEIGHT;
    if (port === "in") return { x: p.x + 1, y: p.y + ht * 0.5 };
    if (port === "fallback") return { x: p.x + w, y: p.y + ht * 0.72 };
    if (port === "out") return { x: p.x + w, y: p.y + ht * 0.38 };
    return { x: p.x + w, y: p.y + ht * 0.5 };
  }

  function refreshEdgeGeometry(onlyNodeKey) {
    for (const item of edgeEls.values()) {
      const e = item.edge;
      if (onlyNodeKey && e.from !== onlyNodeKey && e.to !== onlyNodeKey) continue;
      const fromPort = e.kind === "trigger" ? "trigger" : e.kind === "fallback" ? "fallback" : "out";
      const a = portCoords(e.from, fromPort);
      const b = portCoords(e.to, "in");
      const geom = G.bezierPath(a.x, a.y, b.x, b.y);
      item.path.setAttribute("d", geom.d);
      if (item.hit) item.hit.setAttribute("d", geom.d);
      if (item.control) {
        item.control.style.left = geom.mx.toFixed(1) + "px";
        item.control.style.top = geom.my.toFixed(1) + "px";
      }
    }
  }

  function renderPalette(filterText) {
    clear(dom.paletteList);
    const q = String(filterText || "").trim().toLowerCase();
    const wf = activeWorkflow();
    const hasTask = Boolean(wf && wf.task);
    for (const group of G.PALETTE_GROUPS) {
      const matches = group.items.filter(
        (it) => !q || it.label.toLowerCase().includes(q) || it.desc.toLowerCase().includes(q),
      );
      if (!matches.length) continue;
      const sec = h("div", "palette-group");
      sec.appendChild(h("h3", "palette-group-title", group.title));
      for (const item of matches) {
        const btn = h("button", "palette-item");
        btn.type = "button";
        btn.style.setProperty("--node-color", item.color);
        if (item.type === "task" && hasTask) {
          btn.disabled = true;
          btn.title = "Each workflow already supports one schedule block.";
        }
        const icon = h("span", "palette-item-icon");
        icon.appendChild(G.svgIcon(item.icon, 15));
        const txt = h("span", "palette-item-text");
        txt.appendChild(h("span", "palette-item-label", item.label));
        txt.appendChild(h("span", "palette-item-desc", item.desc));
        btn.appendChild(icon);
        btn.appendChild(txt);
        btn.addEventListener("pointerdown", (ev) => startPaletteDrag(ev, item, btn));
        btn.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            addBlock(item, null, null);
          }
        });
        sec.appendChild(btn);
      }
      dom.paletteList.appendChild(sec);
    }
  }

  function addBlock(item, worldPos, connectFromStepId) {
    let wf = activeWorkflow();
    if (!wf) {
      pushSnapshot();
      wf = G.createBlankWorkflow(state.workflows);
      wf.steps = [];
      state.workflows.push(wf);
      state.activeIndex = state.workflows.length - 1;
      state.positions = G.ensurePositions(wf, true);
    } else {
      pushSnapshot();
    }

    if (item.type === "task") {
      if (wf.task) {
        showToast("This workflow already has a schedule block.", "error");
        return;
      }
      wf.task = {
        enabled: true,
        schedule: { type: "manual" },
        scope: wf.match && wf.match.requires_existing_subtitle ? "existing_subtitles" : "missing_subtitles",
        max_items_per_run: 25,
        only_unprocessed: true,
        continue_on_error: true,
        profile_ids: [],
      };
      if (worldPos) {
        state.positions.task = { x: snapCoord(worldPos.x - G.NODE_WIDTH / 2), y: snapCoord(worldPos.y - 38) };
        G.writePositions(wf, state.positions);
      } else {
        state.positions = G.ensurePositions(wf, false);
        G.writePositions(wf, state.positions);
      }
      state.selection = { type: "node", id: "task" };
    } else if (item.type === "event" || item.type === "webhook") {
      if (!Array.isArray(wf.triggers)) wf.triggers = [];
      if (wf.triggers.length >= G.MAX_TRIGGERS) {
        showToast("Maximum " + G.MAX_TRIGGERS + " triggers per workflow.", "error");
        return;
      }
      if (item.type === "event") {
        const reqExisting = Boolean(wf.match && wf.match.requires_existing_subtitle);
        wf.triggers.push({
          type: "event",
          event: reqExisting ? "subtitle_downloaded" : "media_imported",
          enabled: true,
          filters: { skip_generated: true },
          max_items_per_burst: 25,
          cooldown_seconds: 0,
        });
      } else {
        const used = new Set();
        for (const w of state.workflows) {
          for (const t of w.triggers || []) {
            if (t.type === "webhook" && t.id) used.add(t.id);
          }
        }
        wf.triggers.push({
          type: "webhook",
          id: G.uniqueSlug(wf.id + "_hook", used),
          enabled: true,
          require_signature: false,
          secret_field: "webhook_secret",
          allow_batch: false,
          max_targets: 10,
          allow_param_overrides: false,
          rate_limit_per_minute: 30,
        });
      }
      const key = "trig:" + (wf.triggers.length - 1);
      if (worldPos) {
        state.positions[key] = { x: snapCoord(worldPos.x - G.NODE_WIDTH / 2), y: snapCoord(worldPos.y - 38) };
        G.writePositions(wf, state.positions);
      } else {
        state.positions = G.ensurePositions(wf, false);
        G.writePositions(wf, state.positions);
      }
      state.selection = { type: "node", id: key };
    } else if (item.type === "step") {
      if (!Array.isArray(wf.steps)) wf.steps = [];
      if (wf.steps.length >= G.MAX_STEPS) {
        showToast("Maximum " + G.MAX_STEPS + " steps per workflow.", "error");
        return;
      }
      G.materializeDependsOn(wf);
      const step = G.createStepFromTemplate(item.template, wf.steps);
      let sourceId = connectFromStepId || null;
      if (!sourceId && !worldPos) {
        if (state.selection && state.selection.type === "node" && wf.steps.some((s) => s.id === state.selection.id)) {
          sourceId = state.selection.id;
        } else if (wf.steps.length) {
          const fbTargets = G.getFallbackTargets(wf);
          const primaries = wf.steps.filter((s) => !fbTargets.has(s.id));
          if (primaries.length) sourceId = primaries[primaries.length - 1].id;
        }
      }
      step.depends_on = sourceId ? [sourceId] : [];
      wf.steps.push(step);
      if (worldPos) {
        state.positions[step.id] = { x: snapCoord(worldPos.x - G.NODE_WIDTH / 2), y: snapCoord(worldPos.y - 38) };
      } else if (sourceId && state.positions[sourceId]) {
        const sp = state.positions[sourceId];
        state.positions[step.id] = { x: snapCoord(sp.x + G.COL_GAP), y: snapCoord(sp.y) };
      } else {
        state.positions = G.ensurePositions(wf, false);
      }
      G.writePositions(wf, state.positions);
      state.selection = { type: "node", id: step.id };
    }

    setDirty(true);
    renderAll();
  }

  function startPaletteDrag(ev, item, btn) {
    if (ev.button !== 0 || btn.disabled) return;
    ev.preventDefault();
    const startX = ev.clientX;
    const startY = ev.clientY;
    let dragging = false;

    function onMove(me) {
      const dist = Math.hypot(me.clientX - startX, me.clientY - startY);
      if (!dragging && dist > 6) {
        dragging = true;
        dom.dragGhost.textContent = item.label;
        dom.dragGhost.style.setProperty("--node-color", item.color);
        dom.dragGhost.classList.remove("hidden");
      }
      if (dragging) {
        dom.dragGhost.style.transform = "translate(" + (me.clientX - 96) + "px, " + (me.clientY - 22) + "px)";
        const rect = dom.canvasStage.getBoundingClientRect();
        const over = me.clientX >= rect.left && me.clientX <= rect.right && me.clientY >= rect.top && me.clientY <= rect.bottom;
        dom.canvasStage.classList.toggle("drop-active", over);
      }
    }

    function onUp(ue) {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      dom.dragGhost.classList.add("hidden");
      dom.canvasStage.classList.remove("drop-active");
      if (!dragging) {
        addBlock(item, null, null);
        return;
      }
      const rect = dom.canvasStage.getBoundingClientRect();
      if (ue.clientX >= rect.left && ue.clientX <= rect.right && ue.clientY >= rect.top && ue.clientY <= rect.bottom) {
        addBlock(item, clientToWorld(ue.clientX, ue.clientY), null);
      }
    }

    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  }

  function startNodeDrag(ev, nodeKey, nodeEl) {
    if (ev.button !== 0 || state.spaceDown) return;
    if (ev.target.closest(".port, .quick-add-btn")) return;
    ev.stopPropagation();
    closePopovers();
    select({ type: "node", id: nodeKey });

    const startX = ev.clientX;
    const startY = ev.clientY;
    const origin = state.positions[nodeKey] || { x: 0, y: 0 };
    let moved = false;
    let snapped = false;
    nodeEl.setPointerCapture(ev.pointerId);

    function onMove(me) {
      const dx = (me.clientX - startX) / state.viewport.zoom;
      const dy = (me.clientY - startY) / state.viewport.zoom;
      if (!moved && Math.hypot(me.clientX - startX, me.clientY - startY) > 3) {
        moved = true;
        if (!snapped) {
          pushSnapshot();
          snapped = true;
        }
        nodeEl.classList.add("dragging");
      }
      if (!moved) return;
      const nx = snapCoord(origin.x + dx);
      const ny = snapCoord(origin.y + dy);
      state.positions[nodeKey] = { x: nx, y: ny };
      nodeEl.style.transform = "translate(" + nx + "px, " + ny + "px)";
      refreshEdgeGeometry(nodeKey);
    }

    function onUp() {
      nodeEl.removeEventListener("pointermove", onMove);
      nodeEl.removeEventListener("pointerup", onUp);
      nodeEl.removeEventListener("pointercancel", onUp);
      nodeEl.classList.remove("dragging");
      if (moved) {
        const wf = activeWorkflow();
        if (wf) G.writePositions(wf, state.positions);
        setDirty(true);
      }
    }

    nodeEl.addEventListener("pointermove", onMove);
    nodeEl.addEventListener("pointerup", onUp);
    nodeEl.addEventListener("pointercancel", onUp);
  }

  function startWireDrag(ev, fromStepId, portName, portEl) {
    if (ev.button !== 0) return;
    ev.stopPropagation();
    ev.preventDefault();
    closePopovers();
    const wf = activeWorkflow();
    if (!wf) return;

    const start = portCoords(fromStepId, portName);
    dom.draftEdge.classList.remove("hidden");
    dom.draftEdge.classList.toggle("fallback", portName === "fallback");
    portEl.setPointerCapture(ev.pointerId);

    let snapTarget = null;
    const inPorts = Array.from(dom.nodesLayer.querySelectorAll(".port-in"));

    function clearSnap() {
      if (snapTarget) {
        snapTarget.el.classList.remove("snap-target");
        snapTarget = null;
      }
    }

    function onMove(me) {
      const world = clientToWorld(me.clientX, me.clientY);
      clearSnap();
      let bestDist = 26;
      for (const candidate of inPorts) {
        const toId = candidate.dataset.node;
        if (!toId || toId === fromStepId) continue;
        const r = candidate.getBoundingClientRect();
        const cx = r.left + r.width / 2;
        const cy = r.top + r.height / 2;
        const d = Math.hypot(me.clientX - cx, me.clientY - cy);
        if (d < bestDist) {
          bestDist = d;
          snapTarget = { el: candidate, toId };
        }
      }
      let end = world;
      if (snapTarget) {
        snapTarget.el.classList.add("snap-target");
        end = portCoords(snapTarget.toId, "in");
      }
      dom.draftEdge.setAttribute("d", G.bezierPath(start.x, start.y, end.x, end.y).d);
    }

    function onUp() {
      portEl.removeEventListener("pointermove", onMove);
      portEl.removeEventListener("pointerup", onUp);
      portEl.removeEventListener("pointercancel", onUp);
      dom.draftEdge.classList.add("hidden");
      const target = snapTarget;
      clearSnap();
      if (!target) return;
      pushSnapshot();
      const res = G.connectSteps(wf, fromStepId, portName, target.toId);
      if (!res.ok) {
        state.undoStack.pop();
        updateHistoryButtons();
        showToast(res.error, "error");
        return;
      }
      setDirty(true);
      renderCanvas();
      renderInspector();
    }

    portEl.addEventListener("pointermove", onMove);
    portEl.addEventListener("pointerup", onUp);
    portEl.addEventListener("pointercancel", onUp);
  }

  function openQuickAdd(ev, fromStepId) {
    ev.stopPropagation();
    state.quickAddFor = fromStepId;
    clear(dom.quickAddMenu);
    for (const group of G.PALETTE_GROUPS) {
      for (const item of group.items) {
        if (item.type !== "step") continue;
        const btn = h("button", "quick-add-item");
        btn.type = "button";
        const ic = h("span", "palette-item-icon");
        ic.style.setProperty("--node-color", item.color);
        ic.appendChild(G.svgIcon(item.icon, 14));
        btn.appendChild(ic);
        btn.appendChild(h("span", "", item.label));
        btn.addEventListener("click", () => {
          closePopovers();
          addBlock(item, null, fromStepId);
        });
        dom.quickAddMenu.appendChild(btn);
      }
    }
    const stageRect = dom.canvasStage.getBoundingClientRect();
    const btnRect = ev.currentTarget.getBoundingClientRect();
    let left = btnRect.right - stageRect.left + 8;
    let top = btnRect.top - stageRect.top - 12;
    if (left + 230 > stageRect.width) left = Math.max(8, btnRect.left - stageRect.left - 232);
    if (top + 320 > stageRect.height) top = Math.max(8, stageRect.height - 328);
    dom.quickAddMenu.style.left = left + "px";
    dom.quickAddMenu.style.top = top + "px";
    dom.quickAddMenu.classList.remove("hidden");
  }

  function closePopovers() {
    dom.workflowMenu.classList.add("hidden");
    dom.btnWorkflowPicker.setAttribute("aria-expanded", "false");
    dom.quickAddMenu.classList.add("hidden");
    state.quickAddFor = null;
  }

  function select(sel) {
    state.selection = sel;
    for (const [k, el] of nodeEls.entries()) {
      el.classList.toggle("selected", Boolean(sel && sel.type === "node" && sel.id === k));
    }
    renderEdges();
    renderInspector();
  }

  function createNodeEl(key, cfg) {
    const el = h("div", "node");
    el.dataset.node = key;
    el.style.setProperty("--node-color", cfg.color);
    const pos = state.positions[key] || { x: 0, y: 0 };
    el.style.transform = "translate(" + pos.x + "px, " + pos.y + "px)";
    if (cfg.selected) el.classList.add("selected");
    if (cfg.disabled) el.classList.add("is-disabled");
    if (cfg.errors && cfg.errors.length) el.classList.add("has-error");
    if (cfg.isFallbackTarget) el.classList.add("is-fallback-target");

    const head = h("div", "node-head");
    const icon = h("span", "node-icon");
    icon.appendChild(G.svgIcon(cfg.icon, 15));
    const titles = h("div", "node-titles");
    titles.appendChild(h("div", "node-label", cfg.label));
    titles.appendChild(h("div", "node-kind", cfg.kindLabel));
    head.appendChild(icon);
    head.appendChild(titles);
    el.appendChild(head);

    if (cfg.errors && cfg.errors.length) {
      el.appendChild(h("div", "node-error-text", cfg.errors[0]));
    } else if (cfg.summary) {
      el.appendChild(h("div", "node-summary", cfg.summary));
    }

    if (cfg.isStep) {
      const pIn = h("button", "port port-in");
      pIn.type = "button";
      pIn.dataset.node = key;
      pIn.dataset.port = "in";
      pIn.title = "Input connection";
      pIn.setAttribute("aria-label", "Input port for " + cfg.label);
      el.appendChild(pIn);

      const pOut = h("button", "port port-out");
      pOut.type = "button";
      pOut.dataset.node = key;
      pOut.dataset.port = "out";
      pOut.title = "Drag to connect next step";
      pOut.setAttribute("aria-label", "Next step port for " + cfg.label);
      pOut.addEventListener("pointerdown", (ev) => startWireDrag(ev, key, "out", pOut));
      el.appendChild(pOut);

      const pFb = h("button", "port port-fallback");
      pFb.type = "button";
      pFb.dataset.node = key;
      pFb.dataset.port = "fallback";
      pFb.title = "Drag to connect fallback step on error";
      pFb.setAttribute("aria-label", "Fallback port for " + cfg.label);
      pFb.addEventListener("pointerdown", (ev) => startWireDrag(ev, key, "fallback", pFb));
      el.appendChild(pFb);

      el.appendChild(h("span", "port-hint", "on error"));

      if (cfg.showQuickAdd) {
        const qa = h("button", "quick-add-btn");
        qa.type = "button";
        qa.title = "Add next step";
        qa.setAttribute("aria-label", "Add step after " + cfg.label);
        qa.appendChild(G.svgIcon("plus", 12));
        qa.addEventListener("click", (ev) => openQuickAdd(ev, key));
        el.appendChild(qa);
      }
    } else {
      const pTr = h("span", "port port-trigger");
      pTr.setAttribute("aria-hidden", "true");
      el.appendChild(pTr);
    }

    el.addEventListener("pointerdown", (ev) => startNodeDrag(ev, key, el));
    return el;
  }

  function renderEdges() {
    const wf = activeWorkflow();
    clear(dom.edgesGroup);
    clear(dom.edgeControlsLayer);
    edgeEls.clear();
    if (!wf) return;

    const SVG_NS = "http://www.w3.org/2000/svg";
    const edges = G.computeAllEdges(wf);
    const selId = state.selection && state.selection.type === "edge" ? state.selection.id : null;

    for (const edge of edges) {
      const fromPort = edge.kind === "trigger" ? "trigger" : edge.kind === "fallback" ? "fallback" : "out";
      const a = portCoords(edge.from, fromPort);
      const b = portCoords(edge.to, "in");
      const geom = G.bezierPath(a.x, a.y, b.x, b.y);
      const isSelected = selId === edge.id;

      const path = document.createElementNS(SVG_NS, "path");
      path.setAttribute("d", geom.d);
      path.setAttribute("class", "edge-path " + edge.kind + (isSelected ? " selected" : ""));
      const marker = isSelected
        ? "url(#arrow-selected)"
        : edge.kind === "fallback"
          ? "url(#arrow-fallback)"
          : edge.kind === "trigger"
            ? "url(#arrow-trigger)"
            : "url(#arrow-primary)";
      path.setAttribute("marker-end", marker);
      dom.edgesGroup.appendChild(path);

      let hit = null;
      if (edge.kind !== "trigger") {
        hit = document.createElementNS(SVG_NS, "path");
        hit.setAttribute("d", geom.d);
        hit.setAttribute("class", "edge-hit");
        hit.addEventListener("pointerenter", () => path.classList.add("hovered"));
        hit.addEventListener("pointerleave", () => path.classList.remove("hovered"));
        hit.addEventListener("click", (ev) => {
          ev.stopPropagation();
          closePopovers();
          select({ type: "edge", id: edge.id });
        });
        dom.edgesGroup.appendChild(hit);
      }

      let control = null;
      if (isSelected && edge.kind !== "trigger") {
        control = h("button", "edge-delete-btn");
        control.type = "button";
        control.title = "Disconnect";
        control.setAttribute("aria-label", "Disconnect connection");
        control.appendChild(G.svgIcon("close", 12));
        control.style.left = geom.mx.toFixed(1) + "px";
        control.style.top = geom.my.toFixed(1) + "px";
        control.addEventListener("click", (ev) => {
          ev.stopPropagation();
          pushSnapshot();
          G.disconnectEdge(wf, edge);
          state.selection = { type: "node", id: "entry" };
          setDirty(true);
          renderCanvas();
          renderInspector();
        });
        dom.edgeControlsLayer.appendChild(control);
      } else if (edge.kind === "fallback") {
        control = h("button", "edge-label", "fallback");
        control.type = "button";
        control.style.left = geom.mx.toFixed(1) + "px";
        control.style.top = geom.my.toFixed(1) + "px";
        control.addEventListener("click", (ev) => {
          ev.stopPropagation();
          select({ type: "edge", id: edge.id });
        });
        dom.edgeControlsLayer.appendChild(control);
      }

      edgeEls.set(edge.id, { path, hit, control, edge });
    }
  }

  function renderCanvas() {
    clear(dom.nodesLayer);
    nodeEls.clear();
    const wf = activeWorkflow();
    const empty = !wf;
    dom.emptyState.classList.toggle("hidden", !empty);
    if (!wf) {
      clear(dom.edgesGroup);
      clear(dom.edgeControlsLayer);
      return;
    }

    state.positions = G.ensurePositions(wf, false);
    const errors = mergedNodeErrors(state.activeIndex);
    const stepEdges = G.computeStepEdges(wf);
    const hasPrimaryOut = new Set(stepEdges.filter((e) => e.kind === "primary").map((e) => e.from));
    const fallbackTargets = G.getFallbackTargets(wf);
    const selNode = state.selection && state.selection.type === "node" ? state.selection.id : null;

    const entryEl = createNodeEl("entry", {
      label: "Workflow entry",
      kindLabel: "Start",
      summary: G.entrySummary(wf),
      icon: "play",
      color: "var(--cat-entry)",
      isStep: false,
      disabled: wf.enabled === false,
      selected: selNode === "entry",
      errors: errors.entry,
    });
    dom.nodesLayer.appendChild(entryEl);
    nodeEls.set("entry", entryEl);

    if (wf.task) {
      const taskEl = createNodeEl("task", {
        label: "Schedule",
        kindLabel: "Task trigger",
        summary: G.taskSummary(wf.task),
        icon: "clock",
        color: "var(--cat-trigger)",
        isStep: false,
        disabled: !wf.task.enabled || wf.enabled === false,
        selected: selNode === "task",
        errors: errors.task,
      });
      dom.nodesLayer.appendChild(taskEl);
      nodeEls.set("task", taskEl);
    }

    const trigs = Array.isArray(wf.triggers) ? wf.triggers : [];
    for (let i = 0; i < trigs.length; i += 1) {
      const tr = trigs[i];
      const key = "trig:" + i;
      const isHook = tr.type === "webhook";
      const evOpt = !isHook ? G.EVENT_OPTIONS.find((o) => o.value === tr.event) : null;
      const summary = isHook
        ? (tr.id || wf.id || "hook") + (tr.require_signature ? " (signed)" : "") + (tr.enabled ? "" : " (paused)")
        : (evOpt ? evOpt.label : tr.event) + (tr.enabled === false ? " (paused)" : "");
      const trEl = createNodeEl(key, {
        label: isHook ? "Webhook" : "Event",
        kindLabel: isHook ? "Inbound trigger" : "Event trigger",
        summary,
        icon: isHook ? "webhook" : "bolt",
        color: "var(--cat-trigger)",
        isStep: false,
        disabled: tr.enabled === false || wf.enabled === false,
        selected: selNode === key,
        errors: errors[key],
      });
      dom.nodesLayer.appendChild(trEl);
      nodeEls.set(key, trEl);
    }

    for (const step of wf.steps || []) {
      const meta = G.stepMeta(step);
      const stEl = createNodeEl(step.id, {
        label: step.label || step.id,
        kindLabel: meta.kindLabel,
        summary: G.stepSummary(step),
        icon: meta.icon,
        color: meta.color,
        isStep: true,
        disabled: wf.enabled === false,
        selected: selNode === step.id,
        isFallbackTarget: fallbackTargets.has(step.id),
        showQuickAdd: !hasPrimaryOut.has(step.id),
        errors: errors[step.id],
      });
      dom.nodesLayer.appendChild(stEl);
      nodeEls.set(step.id, stEl);
    }

    renderEdges();
    updateViewportTransform();
  }

  function setSwitchChecked(input, checked, instant) {
    const next = Boolean(checked);
    const wrapper = input.closest(".switch-inline, .switch-row");
    if (!instant) {
      if (wrapper) wrapper.classList.remove("no-transition");
      input.checked = next;
      return;
    }
    if (wrapper) wrapper.classList.add("no-transition");
    input.checked = next;
    // Commit computed styles while transitions are suppressed so removing the
    // class cannot animate from a stale or initial unchecked paint state.
    const track = input.nextElementSibling;
    if (track) {
      void window.getComputedStyle(track).backgroundColor;
      const thumb = track.firstElementChild;
      if (thumb) {
        void window.getComputedStyle(thumb).transform;
        void window.getComputedStyle(thumb).backgroundColor;
      }
    }
    if (wrapper) wrapper.classList.remove("no-transition");
  }

  function renderTopbar(opts) {
    const instant = Boolean(opts && opts.instant);
    const wf = activeWorkflow();
    dom.pickerCount.textContent = String(state.workflows.length);
    if (wf) {
      dom.pickerLabel.textContent = wf.name || wf.id;
      dom.inputWfName.value = wf.name || "";
      dom.inputWfName.disabled = false;
      setSwitchChecked(dom.toggleWfEnabled, wf.enabled !== false, instant);
      dom.toggleWfEnabled.disabled = false;
    } else {
      dom.pickerLabel.textContent = "No workflows";
      dom.inputWfName.value = "";
      dom.inputWfName.disabled = true;
      setSwitchChecked(dom.toggleWfEnabled, false, instant);
      dom.toggleWfEnabled.disabled = true;
    }
    dom.btnPlan.disabled = state.workflows.length === 0;
    dom.btnSave.disabled = state.saving;
    updateSaveStatus();
  }

  function renderWorkflowMenu() {
    clear(dom.workflowMenuList);
    if (!state.workflows.length) {
      const empty = h("div", "field-help", "No workflows yet. Create one or pick a preset.");
      empty.style.padding = "12px";
      dom.workflowMenuList.appendChild(empty);
      return;
    }
    state.workflows.forEach((wf, idx) => {
      const row = h("div", "workflow-menu-row" + (idx === state.activeIndex ? " active" : ""));
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", String(idx === state.activeIndex));
      const info = h("div", "workflow-menu-info");
      info.appendChild(h("div", "workflow-menu-name", wf.name || wf.id));
      info.appendChild(h("div", "workflow-menu-meta", G.workflowMeta(wf)));
      row.appendChild(info);
      const acts = h("div", "workflow-menu-row-actions");
      const dup = h("button", "icon-btn icon-btn-sm");
      dup.type = "button";
      dup.title = "Duplicate";
      dup.appendChild(G.svgIcon("copy", 13));
      dup.addEventListener("click", (ev) => {
        ev.stopPropagation();
        duplicateWorkflowAt(idx);
      });
      const del = h("button", "icon-btn icon-btn-sm");
      del.type = "button";
      del.title = "Delete";
      del.appendChild(G.svgIcon("trash", 13));
      del.addEventListener("click", (ev) => {
        ev.stopPropagation();
        deleteWorkflowAt(idx);
      });
      acts.appendChild(dup);
      acts.appendChild(del);
      row.appendChild(acts);
      row.addEventListener("click", () => {
        closePopovers();
        switchWorkflow(idx);
      });
      dom.workflowMenuList.appendChild(row);
    });
  }

  function switchWorkflow(idx) {
    if (idx < 0 || idx >= state.workflows.length) return;
    state.activeIndex = idx;
    const wf = activeWorkflow();
    state.positions = G.ensurePositions(wf, false);
    state.selection = { type: "node", id: "entry" };
    renderAll();
    fitView();
  }

  function duplicateWorkflowAt(idx) {
    if (state.workflows.length >= G.MAX_WORKFLOWS) {
      showToast("Maximum " + G.MAX_WORKFLOWS + " workflows.", "error");
      return;
    }
    const src = state.workflows[idx];
    if (!src) return;
    pushSnapshot();
    const copy = G.clone(src);
    const used = new Set(state.workflows.map((w) => w.id));
    copy.id = G.uniqueSlug(src.id + "_copy", used);
    copy.name = (src.name || src.id) + " (copy)";
    const usedHooks = new Set();
    for (const w of state.workflows) {
      for (const t of w.triggers || []) {
        if (t.type === "webhook" && t.id) usedHooks.add(t.id);
      }
    }
    for (const t of copy.triggers || []) {
      if (t.type === "webhook") {
        t.id = G.uniqueSlug((t.id || copy.id) + "_copy", usedHooks);
        usedHooks.add(t.id);
      }
    }
    state.workflows.push(copy);
    state.activeIndex = state.workflows.length - 1;
    state.positions = G.ensurePositions(copy, false);
    state.selection = { type: "node", id: "entry" };
    closePopovers();
    setDirty(true);
    renderAll();
    fitView();
  }

  function deleteWorkflowAt(idx) {
    if (idx < 0 || idx >= state.workflows.length) return;
    pushSnapshot();
    state.workflows.splice(idx, 1);
    state.serverErrors = [];
    if (!state.workflows.length) {
      state.activeIndex = -1;
      state.positions = {};
      state.selection = null;
    } else {
      state.activeIndex = Math.min(idx, state.workflows.length - 1);
      state.positions = G.ensurePositions(activeWorkflow(), false);
      state.selection = { type: "node", id: "entry" };
    }
    closePopovers();
    setDirty(true);
    renderAll();
    fitView();
  }

  function deleteNode(key) {
    const wf = activeWorkflow();
    if (!wf || key === "entry") return;
    pushSnapshot();
    if (key === "task") {
      delete wf.task;
      delete state.positions.task;
    } else if (key.startsWith("trig:")) {
      const idx = Number(key.slice(5));
      if (Array.isArray(wf.triggers)) wf.triggers.splice(idx, 1);
      const nextPos = {};
      for (const pk of Object.keys(state.positions)) {
        if (!pk.startsWith("trig:")) nextPos[pk] = state.positions[pk];
        else {
          const ti = Number(pk.slice(5));
          if (ti < idx) nextPos[pk] = state.positions[pk];
          else if (ti > idx) nextPos["trig:" + (ti - 1)] = state.positions[pk];
        }
      }
      state.positions = nextPos;
    } else {
      G.materializeDependsOn(wf);
      wf.steps = (wf.steps || []).filter((s) => s.id !== key);
      for (const s of wf.steps) {
        if (Array.isArray(s.depends_on)) s.depends_on = s.depends_on.filter((d) => d !== key);
        if (s.on_error === "fallback" && s.fallback_step_id === key) {
          s.on_error = "fail";
          delete s.fallback_step_id;
        }
      }
      delete state.positions[key];
    }
    G.writePositions(wf, state.positions);
    state.selection = { type: "node", id: "entry" };
    setDirty(true);
    renderAll();
  }

  function duplicateStep(stepId) {
    const wf = activeWorkflow();
    if (!wf || !Array.isArray(wf.steps)) return;
    if (wf.steps.length >= G.MAX_STEPS) {
      showToast("Maximum " + G.MAX_STEPS + " steps per workflow.", "error");
      return;
    }
    const src = wf.steps.find((s) => s.id === stepId);
    if (!src) return;
    pushSnapshot();
    G.materializeDependsOn(wf);
    const copy = G.clone(src);
    const used = new Set(wf.steps.map((s) => s.id));
    copy.id = G.uniqueSlug(src.id + "_2", used);
    copy.label = (src.label || src.id) + " (copy)";
    copy.depends_on = [src.id];
    if (copy.on_error === "fallback") {
      copy.on_error = "fail";
      delete copy.fallback_step_id;
    }
    wf.steps.push(copy);
    const sp = state.positions[src.id] || { x: 360, y: 120 };
    state.positions[copy.id] = { x: snapCoord(sp.x + G.COL_GAP), y: snapCoord(sp.y + 40) };
    G.writePositions(wf, state.positions);
    state.selection = { type: "node", id: copy.id };
    setDirty(true);
    renderAll();
  }

  function renameStep(oldId, newId) {
    const wf = activeWorkflow();
    if (!wf || oldId === newId) return;
    if (!G.SLUG_RE.test(newId)) {
      showToast("Step ID must be 2 to 64 lowercase letters, digits, underscores, or hyphens.", "error");
      renderInspector();
      return;
    }
    if ((wf.steps || []).some((s) => s.id === newId)) {
      showToast("A step with that ID already exists.", "error");
      renderInspector();
      return;
    }
    pushSnapshot();
    for (const s of wf.steps || []) {
      if (s.id === oldId) s.id = newId;
      if (Array.isArray(s.depends_on)) s.depends_on = s.depends_on.map((d) => (d === oldId ? newId : d));
      if (s.fallback_step_id === oldId) s.fallback_step_id = newId;
    }
    if (state.positions[oldId]) {
      state.positions[newId] = state.positions[oldId];
      delete state.positions[oldId];
      G.writePositions(wf, state.positions);
    }
    state.selection = { type: "node", id: newId };
    setDirty(true);
    renderAll();
  }

  const inspectorApi = {
    snapshot: pushSnapshot,
    mutated: (opts) => {
      if (opts && opts.snapshot) pushSnapshot();
      state.serverErrors = [];
      setDirty(true);
      if (opts && opts.canvas) renderCanvas();
      if (opts && opts.topbar) renderTopbar();
      if (opts && opts.inspector) renderInspector();
      renderPalette(dom.paletteSearch.value);
    },
    deleteNode,
    duplicateStep,
    renameStep,
    duplicateWorkflow: () => duplicateWorkflowAt(state.activeIndex),
    deleteWorkflow: () => deleteWorkflowAt(state.activeIndex),
    copyText,
    toast: showToast,
    hasWebhookSecret: () => Boolean(state.secretsConfigured && state.secretsConfigured.webhook_secret),
    openSecretModal: () => openSecretModal(),
  };

  function renderInspector() {
    I.renderInspector(
      {
        title: dom.inspectorTitle,
        subtitle: dom.inspectorSubtitle,
        icon: dom.inspectorIcon,
        body: dom.inspectorBody,
      },
      activeWorkflow(),
      state.selection,
      mergedNodeErrors(state.activeIndex),
      inspectorApi,
    );
  }

  function renderAll(opts) {
    const instant = opts && Object.prototype.hasOwnProperty.call(opts, "instant") ? Boolean(opts.instant) : true;
    renderTopbar({ instant });
    renderPalette(dom.paletteSearch.value);
    renderCanvas();
    renderInspector();
  }

  /* Modals */
  function openModal(title, buildBody, buildFooter) {
    closePopovers();
    dom.modalTitle.textContent = title;
    clear(dom.modalBody);
    clear(dom.modalFooter);
    buildBody(dom.modalBody);
    buildFooter(dom.modalFooter);
    dom.modalBackdrop.classList.remove("hidden");
  }

  function closeModal() {
    dom.modalBackdrop.classList.add("hidden");
  }

  async function addPreset(presetId) {
    closeModal();
    if (state.workflows.length >= G.MAX_WORKFLOWS) {
      showToast("Maximum " + G.MAX_WORKFLOWS + " workflows.", "error");
      return;
    }
    const cfg = currentConfigWithDraft();
    cfg.preset_to_add = presetId;
    try {
      const res = await callHost({
        type: "bazarr:plugin-settings-action",
        actionId: "add_preset",
        config: cfg,
      });
      if (!res || res.ok === false || !res.value) {
        showToast((res && (res.error || res.message)) || "Could not add preset.", "error");
        return;
      }
      const next = JSON.parse(res.value);
      pushSnapshot();
      state.workflows = next;
      state.activeIndex = next.length - 1;
      const wf = activeWorkflow();
      state.positions = G.ensurePositions(wf, true);
      G.writePositions(wf, state.positions);
      state.selection = { type: "node", id: "entry" };
      setDirty(true);
      renderAll();
      fitView();
      showToast("Added preset. Click Save to apply.", "success");
    } catch (err) {
      showToast(err.message || "Could not add preset.", "error");
    }
  }

  function openPresetModal() {
    openModal(
      "Create workflow from preset",
      (body) => {
        body.appendChild(h("p", "field-help", "Pick a starter pipeline to append to your workflows, then customize blocks on the canvas."));
        for (const p of G.PRESET_LIST) {
          const btn = h("button", "preset-option");
          btn.type = "button";
          btn.appendChild(h("span", "preset-option-title", p.name));
          btn.appendChild(h("span", "preset-option-desc", p.description));
          btn.addEventListener("click", () => void addPreset(p.id));
          body.appendChild(btn);
        }
      },
      (footer) => {
        const blank = h("button", "btn btn-subtle", "Start blank");
        blank.type = "button";
        blank.addEventListener("click", () => {
          closeModal();
          createBlank();
        });
        const cancel = h("button", "btn btn-subtle", "Cancel");
        cancel.type = "button";
        cancel.addEventListener("click", closeModal);
        footer.appendChild(blank);
        footer.appendChild(cancel);
      },
    );
  }

  function openSecretModal() {
    const configured = Boolean(state.secretsConfigured && state.secretsConfigured.webhook_secret);
    const input = h("input", "input mono");
    input.type = "password";
    input.autocomplete = "new-password";
    input.placeholder = configured ? "Enter new secret to replace" : "Enter shared HMAC-SHA256 secret";
    const status = h(
      "div",
      "field-help",
      configured
        ? "Status: configured (stored encrypted inside Bazarr+ and never sent to the worker)."
        : "Status: not configured. Required only for webhooks with HMAC signature verification enabled.",
    );

    openModal(
      "Webhook signing secret",
      (body) => {
        body.appendChild(status);
        const wrap = h("div", "field");
        wrap.appendChild(h("label", "field-label", "HMAC-SHA256 secret"));
        wrap.appendChild(input);
        body.appendChild(wrap);
      },
      (footer) => {
        if (configured) {
          const clearBtn = h("button", "btn btn-danger", "Clear secret");
          clearBtn.type = "button";
          clearBtn.addEventListener("click", async () => {
            try {
              const saved = await callHost({
                type: "bazarr:plugin-settings-save",
                config: {},
                clearSecrets: ["webhook_secret"],
              });
              state.secretsConfigured = (saved && saved.secretsConfigured) || {};
              postToHost({ type: "bazarr:plugin-dirty", dirty: state.dirty });
              closeModal();
              renderInspector();
              showToast("Webhook secret cleared.", "success");
            } catch (err) {
              showToast(err.message || "Could not clear secret.", "error");
            }
          });
          footer.appendChild(clearBtn);
        }
        const cancel = h("button", "btn btn-subtle", "Cancel");
        cancel.type = "button";
        cancel.addEventListener("click", closeModal);
        const save = h("button", "btn btn-primary", "Save secret");
        save.type = "button";
        save.addEventListener("click", async () => {
          const val = input.value;
          if (!val) {
            showToast("Enter a secret value first.", "error");
            return;
          }
          try {
            const saved = await callHost({
              type: "bazarr:plugin-settings-save",
              config: {},
              secrets: { webhook_secret: val },
            });
            state.secretsConfigured = (saved && saved.secretsConfigured) || { webhook_secret: true };
            postToHost({ type: "bazarr:plugin-dirty", dirty: state.dirty });
            closeModal();
            renderInspector();
            showToast("Webhook secret saved.", "success");
          } catch (err) {
            showToast(err.message || "Could not save secret.", "error");
          }
        });
        footer.appendChild(cancel);
        footer.appendChild(save);
      },
    );
    setTimeout(() => input.focus(), 20);
  }

  function openJsonModal() {
    const area = h("textarea", "textarea json-editor");
    area.value = JSON.stringify(state.workflows, null, 2);
    const errLine = h("div", "field-error hidden");
    const fileInput = document.createElement("input");
    fileInput.type = "file";
    fileInput.accept = ".json,application/json";
    fileInput.className = "hidden";
    fileInput.addEventListener("change", () => {
      const f = fileInput.files && fileInput.files[0];
      if (!f) return;
      const reader = new FileReader();
      reader.onload = () => {
        area.value = String(reader.result || "");
        errLine.classList.add("hidden");
      };
      reader.readAsText(f);
    });

    openModal(
      "Workflows JSON (import and export)",
      (body) => {
        body.appendChild(h("p", "field-help", "Advanced view of the underlying workflows_json array. Changes made on the canvas stay in sync with this format."));
        body.appendChild(fileInput);
        body.appendChild(area);
        body.appendChild(errLine);
      },
      (footer) => {
        const imp = h("button", "btn btn-subtle", "Import file");
        imp.type = "button";
        imp.addEventListener("click", () => fileInput.click());
        const exp = h("button", "btn btn-subtle", "Export file");
        exp.type = "button";
        exp.addEventListener("click", () => {
          postToHost({ type: "bazarr:plugin-download", filename: "bazarr-workflows.json", content: area.value });
        });
        const copy = h("button", "btn btn-subtle", "Copy");
        copy.type = "button";
        copy.addEventListener("click", () => copyText(area.value, "Copied workflows JSON."));
        const cancel = h("button", "btn btn-subtle", "Close");
        cancel.type = "button";
        cancel.addEventListener("click", closeModal);
        const apply = h("button", "btn btn-primary", "Apply to canvas");
        apply.type = "button";
        apply.addEventListener("click", () => {
          let parsed;
          try {
            parsed = JSON.parse(area.value);
          } catch (e) {
            errLine.textContent = "Invalid JSON: " + e.message;
            errLine.classList.remove("hidden");
            return;
          }
          if (!Array.isArray(parsed)) {
            errLine.textContent = "JSON must be an array of workflow objects.";
            errLine.classList.remove("hidden");
            return;
          }
          pushSnapshot();
          state.workflows = parsed;
          state.activeIndex = parsed.length ? Math.min(Math.max(0, state.activeIndex), parsed.length - 1) : -1;
          state.positions = activeWorkflow() ? G.ensurePositions(activeWorkflow(), false) : {};
          state.selection = activeWorkflow() ? { type: "node", id: "entry" } : null;
          state.serverErrors = [];
          setDirty(true);
          closeModal();
          renderAll();
          fitView();
          showToast("Applied JSON to canvas.", "success");
        });
        footer.appendChild(imp);
        footer.appendChild(exp);
        footer.appendChild(copy);
        footer.appendChild(cancel);
        footer.appendChild(apply);
      },
    );
  }

  async function validateAndPlan() {
    const cfg = currentConfigWithDraft();
    if (cfg.workflows_json.length > G.MAX_JSON_CHARS) {
      showToast("Workflows exceed the " + G.MAX_JSON_CHARS + " character limit.", "error");
      return;
    }
    try {
      const valRes = await callHost({
        type: "bazarr:plugin-settings-action",
        actionId: "validate_all",
        config: cfg,
      });
      if (!valRes || !valRes.valid) {
        const errs = (valRes && valRes.errors) || [(valRes && valRes.message) || "Validation failed."];
        state.serverErrors = G.mapServerErrorsToWorkflows(errs, state.workflows);
        renderCanvas();
        renderInspector();
        openModal(
          "Validation issues",
          (body) => {
            body.appendChild(h("p", "field-help", "Click an issue to jump to that workflow."));
            for (const msg of errs) {
              const b = h("button", "plan-err-item", msg);
              b.type = "button";
              b.addEventListener("click", () => {
                const m = /^workflows\[(\d+)\]/.exec(msg);
                closeModal();
                if (m) switchWorkflow(Number(m[1]));
              });
              body.appendChild(b);
            }
          },
          (footer) => {
            const ok = h("button", "btn btn-primary", "Close");
            ok.type = "button";
            ok.addEventListener("click", closeModal);
            footer.appendChild(ok);
          },
        );
        return;
      }

      state.serverErrors = [];
      renderCanvas();
      renderInspector();

      const planRes = await callHost({
        type: "bazarr:plugin-settings-action",
        actionId: "dry_run_plan",
        config: cfg,
      });
      openModal(
        "Validation and execution plan",
        (body) => {
          body.appendChild(h("div", "plan-ok", valRes.message || "All workflows are valid."));
          for (const w of (planRes && planRes.warnings) || []) {
            body.appendChild(h("div", "plan-warn", w));
          }
          const plans = (planRes && planRes.plans) || [];
          if (!plans.length) {
            body.appendChild(h("div", "field-help", "No enabled workflows to schedule."));
            return;
          }
          for (const pl of plans) {
            const blk = h("div", "plan-block");
            blk.appendChild(h("div", "preset-option-title", pl.name + " (" + pl.id + ")"));
            for (let i = 0; i < (pl.steps || []).length; i += 1) {
              const st = pl.steps[i];
              const row = h("div", "plan-step-row");
              const left = (i + 1) + ". " + st.label + (st.on_error === "fallback" && st.fallback_step_id ? " (fallback: " + st.fallback_step_id + ")" : "");
              row.appendChild(h("span", "", left));
              row.appendChild(h("span", st.available ? "field-help" : "plan-warn", st.resolved || "ok"));
              blk.appendChild(row);
            }
            body.appendChild(blk);
          }
        },
        (footer) => {
          const ok = h("button", "btn btn-primary", "Done");
          ok.type = "button";
          ok.addEventListener("click", closeModal);
          footer.appendChild(ok);
        },
      );
    } catch (err) {
      showToast(err.message || "Validation failed.", "error");
    }
  }

  async function saveWorkflows() {
    if (state.saving) return;
    const cfg = currentConfigWithDraft();
    if (cfg.workflows_json.length > G.MAX_JSON_CHARS) {
      showToast("Workflows exceed the " + G.MAX_JSON_CHARS + " character limit.", "error");
      return;
    }
    state.saving = true;
    dom.btnSave.disabled = true;
    updateSaveStatus();
    try {
      const saved = await callHost({
        type: "bazarr:plugin-settings-save",
        config: { workflows_json: cfg.workflows_json },
      });
      state.config = (saved && saved.config) || cfg;
      state.secretsConfigured = (saved && saved.secretsConfigured) || state.secretsConfigured;
      state.serverErrors = [];
      state.saving = false;
      setDirty(false);
      renderTopbar();
      renderCanvas();
      showToast("Workflows saved.", "success");
    } catch (err) {
      state.saving = false;
      dom.btnSave.disabled = false;
      updateSaveStatus("Save failed");
      showToast(err.message || "Could not save workflows.", "error");
    }
  }

  function createBlank() {
    if (state.workflows.length >= G.MAX_WORKFLOWS) {
      showToast("Maximum " + G.MAX_WORKFLOWS + " workflows.", "error");
      return;
    }
    pushSnapshot();
    const wf = G.createBlankWorkflow(state.workflows);
    state.workflows.push(wf);
    state.activeIndex = state.workflows.length - 1;
    state.positions = G.ensurePositions(wf, true);
    G.writePositions(wf, state.positions);
    state.selection = { type: "node", id: "entry" };
    setDirty(true);
    renderAll();
    fitView();
  }

  function hydrate(msg) {
    state.initialized = true;
    state.config = msg.config && typeof msg.config === "object" ? msg.config : {};
    state.secretsConfigured = msg.secretsConfigured && typeof msg.secretsConfigured === "object" ? msg.secretsConfigured : {};
    applyTheme(msg.theme);

    let parsed = [];
    const raw = state.config.workflows_json;
    if (typeof raw === "string" && raw.trim()) {
      try {
        const decoded = JSON.parse(raw);
        if (Array.isArray(decoded)) parsed = decoded;
      } catch (_err) {
        parsed = [];
        showToast("Saved workflows JSON could not be parsed.", "error");
      }
    }
    state.workflows = parsed;
    state.activeIndex = parsed.length ? 0 : -1;
    const wf = activeWorkflow();
    state.positions = wf ? G.ensurePositions(wf, false) : {};
    state.selection = wf ? { type: "node", id: "entry" } : null;
    state.serverErrors = [];
    state.undoStack = [];
    state.redoStack = [];
    setDirty(false);
    renderAll();
    updateHistoryButtons();
    requestAnimationFrame(() => fitView());
  }

  function bindEvents() {
    dom.btnTogglePalette.addEventListener("click", () => {
      state.paletteOpen = !state.paletteOpen;
      dom.palettePane.classList.toggle("collapsed", !state.paletteOpen);
      dom.btnTogglePalette.setAttribute("aria-expanded", String(state.paletteOpen));
    });
    dom.btnToggleInspector.addEventListener("click", () => {
      state.inspectorOpen = !state.inspectorOpen;
      dom.inspectorPane.classList.toggle("collapsed", !state.inspectorOpen);
      dom.btnToggleInspector.setAttribute("aria-expanded", String(state.inspectorOpen));
    });
    dom.btnWorkflowPicker.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const wasHidden = dom.workflowMenu.classList.contains("hidden");
      closePopovers();
      if (wasHidden) {
        renderWorkflowMenu();
        dom.workflowMenu.classList.remove("hidden");
        dom.btnWorkflowPicker.setAttribute("aria-expanded", "true");
      }
    });
    dom.btnMenuNew.addEventListener("click", () => {
      closePopovers();
      createBlank();
    });
    dom.btnMenuPreset.addEventListener("click", openPresetModal);
    dom.btnPresets.addEventListener("click", openPresetModal);
    dom.btnEmptyPreset.addEventListener("click", openPresetModal);
    dom.btnEmptyBlank.addEventListener("click", createBlank);
    dom.btnSecret.addEventListener("click", openSecretModal);
    dom.btnJson.addEventListener("click", openJsonModal);
    dom.btnPlan.addEventListener("click", () => void validateAndPlan());
    dom.btnSave.addEventListener("click", () => void saveWorkflows());

    dom.inputWfName.addEventListener("input", () => {
      const wf = activeWorkflow();
      if (!wf) return;
      wf.name = dom.inputWfName.value;
      dom.pickerLabel.textContent = wf.name || wf.id;
      setDirty(true);
      if (state.selection && state.selection.type === "node" && state.selection.id === "entry") {
        renderInspector();
      }
    });
    dom.toggleWfEnabled.addEventListener("change", () => {
      const wf = activeWorkflow();
      if (!wf) return;
      pushSnapshot();
      wf.enabled = dom.toggleWfEnabled.checked;
      setDirty(true);
      renderCanvas();
      renderInspector();
    });

    dom.paletteSearch.addEventListener("input", () => renderPalette(dom.paletteSearch.value));

    dom.btnUndo.addEventListener("click", undo);
    dom.btnRedo.addEventListener("click", redo);
    dom.btnZoomIn.addEventListener("click", () => {
      const r = dom.canvasStage.getBoundingClientRect();
      zoomAt(1.18, r.left + r.width / 2, r.top + r.height / 2);
    });
    dom.btnZoomOut.addEventListener("click", () => {
      const r = dom.canvasStage.getBoundingClientRect();
      zoomAt(1 / 1.18, r.left + r.width / 2, r.top + r.height / 2);
    });
    dom.btnZoomReset.addEventListener("click", () => {
      const r = dom.canvasStage.getBoundingClientRect();
      zoomAt(1 / state.viewport.zoom, r.left + r.width / 2, r.top + r.height / 2);
    });
    dom.btnFit.addEventListener("click", fitView);
    dom.btnLayout.addEventListener("click", () => {
      const wf = activeWorkflow();
      if (!wf) return;
      pushSnapshot();
      state.positions = G.ensurePositions(wf, true);
      G.writePositions(wf, state.positions);
      setDirty(true);
      renderCanvas();
      fitView();
    });
    dom.btnSnap.addEventListener("click", () => {
      state.snap = !state.snap;
      dom.btnSnap.classList.toggle("active", state.snap);
      dom.btnSnap.setAttribute("aria-pressed", String(state.snap));
    });

    // Canvas pan and background click
    dom.canvasStage.addEventListener("pointerdown", (ev) => {
      if (ev.target.closest(".canvas-controls, .popover-menu, .empty-actions")) return;
      const isMiddle = ev.button === 1;
      const isBg = !ev.target.closest(".node, .edge-hit, .edge-label, .edge-delete-btn");
      if (!isMiddle && !isBg && !state.spaceDown) return;
      if (isMiddle) ev.preventDefault();
      closePopovers();
      const startX = ev.clientX;
      const startY = ev.clientY;
      const origX = state.viewport.x;
      const origY = state.viewport.y;
      let panned = false;
      dom.canvasStage.classList.add("panning");
      dom.canvasStage.setPointerCapture(ev.pointerId);

      function onMove(me) {
        if (!panned && Math.hypot(me.clientX - startX, me.clientY - startY) > 3) panned = true;
        if (!panned) return;
        state.viewport.x = origX + (me.clientX - startX);
        state.viewport.y = origY + (me.clientY - startY);
        updateViewportTransform();
      }
      function onUp() {
        dom.canvasStage.removeEventListener("pointermove", onMove);
        dom.canvasStage.removeEventListener("pointerup", onUp);
        dom.canvasStage.removeEventListener("pointercancel", onUp);
        dom.canvasStage.classList.remove("panning");
        if (!panned && isBg && activeWorkflow()) {
          select({ type: "node", id: "entry" });
        }
      }
      dom.canvasStage.addEventListener("pointermove", onMove);
      dom.canvasStage.addEventListener("pointerup", onUp);
      dom.canvasStage.addEventListener("pointercancel", onUp);
    });

    dom.canvasStage.addEventListener(
      "wheel",
      (ev) => {
        if (ev.target.closest(".popover-menu")) return;
        ev.preventDefault();
        const factor = ev.deltaY < 0 ? 1.09 : 1 / 1.09;
        zoomAt(factor, ev.clientX, ev.clientY);
      },
      { passive: false },
    );

    dom.btnModalClose.addEventListener("click", closeModal);
    dom.modalBackdrop.addEventListener("click", (ev) => {
      if (ev.target === dom.modalBackdrop) closeModal();
    });

    document.addEventListener("click", (ev) => {
      if (!ev.target.closest(".workflow-picker-wrap, .quick-add-menu, .quick-add-btn")) {
        closePopovers();
      }
    });

    window.addEventListener("keydown", (ev) => {
      const tag = document.activeElement && document.activeElement.tagName;
      const typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
      const modalOpen = !dom.modalBackdrop.classList.contains("hidden");

      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
        ev.preventDefault();
        if (!modalOpen) void saveWorkflows();
        return;
      }
      if (ev.key === "Escape") {
        if (modalOpen) closeModal();
        else closePopovers();
        return;
      }
      if (typing || modalOpen) return;

      if (ev.code === "Space") {
        state.spaceDown = true;
        return;
      }
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "z") {
        ev.preventDefault();
        if (ev.shiftKey) redo();
        else undo();
        return;
      }
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "y") {
        ev.preventDefault();
        redo();
        return;
      }
      if (ev.key.toLowerCase() === "f" || ev.key === "0") {
        ev.preventDefault();
        fitView();
        return;
      }
      if (ev.key === "Delete" || ev.key === "Backspace") {
        if (!state.selection) return;
        const wf = activeWorkflow();
        if (!wf) return;
        if (state.selection.type === "node" && state.selection.id !== "entry") {
          ev.preventDefault();
          deleteNode(state.selection.id);
        } else if (state.selection.type === "edge") {
          ev.preventDefault();
          const item = edgeEls.get(state.selection.id);
          if (item && item.edge.kind !== "trigger") {
            pushSnapshot();
            G.disconnectEdge(wf, item.edge);
            state.selection = { type: "node", id: "entry" };
            setDirty(true);
            renderCanvas();
            renderInspector();
          }
        }
      }
    });

    window.addEventListener("keyup", (ev) => {
      if (ev.code === "Space") state.spaceDown = false;
    });

    function handleHostMessage(msg) {
      if (!msg || typeof msg !== "object") return;
      if (msg.type === "bazarr:plugin-init") {
        hydrate(msg);
      } else if (msg.type === "bazarr:plugin-theme") {
        applyTheme(msg.theme);
      } else if (msg.type === "bazarr:plugin-rpc-result") {
        const pending = state.pendingRpc[msg.id];
        if (!pending) return;
        delete state.pendingRpc[msg.id];
        if (msg.ok) pending.resolve(msg.data);
        else pending.reject(new Error(msg.error || "Request failed."));
      }
    }

    window.addEventListener("message", (event) => {
      if (state.hostPort) return;
      if (event.source !== window.parent) return;
      const msg = event.data;
      if (!msg || typeof msg !== "object") return;
      if (msg.type === "bazarr:plugin-init" && event.ports && event.ports[0]) {
        const port = event.ports[0];
        state.hostPort = port;
        port.onmessage = (portEvent) => handleHostMessage(portEvent.data);
        if (typeof port.start === "function") port.start();
      }
      handleHostMessage(msg);
    });
  }

  function init() {
    const ids = [
      "btn-toggle-palette", "btn-toggle-inspector", "btn-workflow-picker", "picker-label",
      "picker-count", "picker-chevron", "workflow-menu", "workflow-menu-list",
      "btn-menu-new", "btn-menu-preset", "input-wf-name", "toggle-wf-enabled",
      "save-status", "btn-presets", "btn-secret", "btn-json", "btn-plan", "btn-save",
      "palette-pane", "palette-search", "palette-list", "canvas-stage", "canvas-viewport",
      "edges-group", "draft-edge", "edge-controls-layer", "nodes-layer", "empty-state",
      "btn-empty-preset", "btn-empty-blank", "btn-undo", "btn-redo",
      "btn-zoom-out", "btn-zoom-reset", "btn-zoom-in", "btn-fit", "btn-layout", "btn-snap",
      "toast", "quick-add-menu", "inspector-pane", "inspector-icon", "inspector-title",
      "inspector-subtitle", "inspector-body", "modal-backdrop", "modal-title",
      "btn-modal-close", "modal-body", "modal-footer", "drag-ghost",
    ];
    for (const id of ids) {
      const camel = id.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      dom[camel] = byId(id);
    }
    dom.btnTogglePalette.appendChild(G.svgIcon("sidebar", 16));
    dom.btnToggleInspector.appendChild(G.svgIcon("panelRight", 16));
    dom.pickerChevron.appendChild(G.svgIcon("chevron", 14));
    dom.btnUndo.appendChild(G.svgIcon("undo", 15));
    dom.btnRedo.appendChild(G.svgIcon("redo", 15));
    dom.btnZoomOut.appendChild(G.svgIcon("minus", 14));
    dom.btnZoomIn.appendChild(G.svgIcon("plus", 14));
    dom.btnFit.appendChild(G.svgIcon("fit", 14));
    dom.btnModalClose.appendChild(G.svgIcon("close", 16));

    bindEvents();
    renderPalette("");
    if (!state.readySent) {
      state.readySent = true;
      window.parent.postMessage({ type: "bazarr:plugin-ui-ready" }, "*");
    }
  }

  init();
})();
