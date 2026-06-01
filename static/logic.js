/* PiFace function-block editor.
   Self-contained module that talks to the existing socket created in app.js. */
(() => {
  const socket = window.PIFACE && window.PIFACE.socket;
  if (!socket) { console.error("logic.js: no socket"); return; }

  const $ = (s, ctx = document) => ctx.querySelector(s);
  const $$ = (s, ctx = document) => Array.from(ctx.querySelectorAll(s));
  const mk = (tag, cls, html) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (html !== undefined) el.innerHTML = html;
    return el;
  };

  // ============================================================
  // State
  // ============================================================
  let blockDefs = {};                  // server catalogue
  let blocks = {};                     // id -> {id, type, x, y, params}
  let connections = [];                // [{from:[bid,port], to:[bid,port]}]
  let nextNumByType = {};              // for unique ids
  let selectedBlockId = null;
  let selectedConnIdx = null;
  let pendingConn = null;              // {from:[bid,port], startX, startY}
  let zoom = 1.0;
  let pan = { x: 0, y: 0 };
  let liveState = {};                  // bid -> {in:{port:bool}, out:{port:bool}}
  let programs = {};                   // name -> program
  let currentProgramName = null;
  let engine = { running: false, name: null };
  let mouseX = 0, mouseY = 0;

  // Undo/Redo + clipboard
  const undoStack = [];
  const redoStack = [];
  let clipboard = null;
  let suppressUndo = false;
  const MAX_UNDO = 60;

  // ============================================================
  // DOM handles
  // ============================================================
  const elPaletteGroups = $("#palette-groups");
  const elPaletteSearch = $("#palette-search");
  const elViewport = $("#editor-viewport");
  const elCanvas = $("#editor-canvas");
  const elSvg = $("#editor-svg");
  const elSvgConns = $("#svg-connections");
  const elPending = $("#pending-conn");
  const elBlocksLayer = $("#editor-blocks");
  const elZoomLabel = $("#zoom-label");
  const elEditorInfo = $("#editor-info");
  const elEngineStatus = $("#engine-status");
  const elProgramName = $("#program-name");
  const elProgramSelect = $("#program-select");
  const elBlockProps = $("#block-props-body");

  // ============================================================
  // Pan & zoom
  // ============================================================
  function applyTransform() {
    elCanvas.style.transform = `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`;
    elZoomLabel.textContent = `${Math.round(zoom * 100)}%`;
  }
  function setZoom(z, originClientX, originClientY) {
    z = Math.max(0.3, Math.min(2.5, z));
    if (originClientX !== undefined) {
      const vp = elViewport.getBoundingClientRect();
      const vx = originClientX - vp.left;
      const vy = originClientY - vp.top;
      // keep the point under cursor stable
      const cx = (vx - pan.x) / zoom;
      const cy = (vy - pan.y) / zoom;
      pan.x = vx - cx * z;
      pan.y = vy - cy * z;
    }
    zoom = z;
    applyTransform();
  }
  function resetView() {
    pan = { x: 40, y: 30 };
    zoom = 1.0;
    applyTransform();
  }
  resetView();

  $("#btn-zoom-in").addEventListener("click", () => setZoom(zoom * 1.2));
  $("#btn-zoom-out").addEventListener("click", () => setZoom(zoom / 1.2));
  $("#btn-zoom-reset").addEventListener("click", resetView);

  elViewport.addEventListener("wheel", (e) => {
    if (e.ctrlKey || e.metaKey) {
      e.preventDefault();
      setZoom(zoom * (e.deltaY < 0 ? 1.1 : 0.9), e.clientX, e.clientY);
    } else {
      pan.x -= e.deltaX;
      pan.y -= e.deltaY;
      applyTransform();
    }
  }, { passive: false });

  // Middle-button pan
  let panning = null;
  elViewport.addEventListener("mousedown", (e) => {
    if (e.button === 1 || (e.button === 0 && e.target === elViewport)) {
      panning = { sx: e.clientX, sy: e.clientY, px: pan.x, py: pan.y };
      e.preventDefault();
      if (e.button !== 1) cancelPending();
      deselectAll();
    }
  });
  window.addEventListener("mousemove", (e) => {
    if (panning) {
      pan.x = panning.px + (e.clientX - panning.sx);
      pan.y = panning.py + (e.clientY - panning.sy);
      applyTransform();
    }
  });
  window.addEventListener("mouseup", () => { panning = null; });

  // Convert client coords → canvas coords
  function clientToCanvas(cx, cy) {
    const vp = elViewport.getBoundingClientRect();
    return {
      x: (cx - vp.left - pan.x) / zoom,
      y: (cy - vp.top - pan.y) / zoom,
    };
  }

  // ============================================================
  // Palette
  // ============================================================
  const CATEGORY_ORDER = ["io", "logic", "timers", "memory", "counter", "edges", "constants", "time"];
  const CATEGORY_LABELS = {
    io: "I/O", logic: "Logik", timers: "Timer", memory: "Speicher",
    counter: "Zähler", edges: "Flanken", constants: "Konstanten", time: "Zeit",
  };

  function renderPalette() {
    elPaletteGroups.innerHTML = "";
    const byCat = {};
    Object.entries(blockDefs).forEach(([t, d]) => {
      (byCat[d.category] = byCat[d.category] || []).push([t, d]);
    });
    CATEGORY_ORDER.forEach((cat) => {
      if (!byCat[cat]) return;
      const grp = mk("div", "palette-group");
      grp.appendChild(mk("h3", null, CATEGORY_LABELS[cat] || cat));
      byCat[cat].forEach(([t, d]) => {
        const item = mk("div", "palette-item");
        item.draggable = true;
        item.dataset.type = t;
        item.title = d.help || "";
        item.innerHTML = `<span class="pi-icon">${shortIcon(t, d)}</span><span>${d.label}</span>`;
        item.addEventListener("dragstart", (e) => {
          e.dataTransfer.setData("piface/block-type", t);
          e.dataTransfer.effectAllowed = "copy";
        });
        grp.appendChild(item);
      });
      elPaletteGroups.appendChild(grp);
    });
  }

  function shortIcon(t, d) {
    if (t === "input") return "IN";
    if (t === "output") return "OUT";
    if (t === "const_high") return "1";
    if (t === "const_low") return "0";
    if (t === "ton") return "T↑";
    if (t === "tof") return "T↓";
    if (t === "tp") return "TP";
    if (t === "stairwell") return "TL";
    if (t === "blinker") return "🌟";
    if (t === "counter") return "Σ";
    if (t === "marker") return "M";
    if (t === "rs_ff") return "RS";
    if (t === "edge_rise") return "↑";
    if (t === "edge_fall") return "↓";
    if (t === "schedule") return "🕐";
    return d.label.slice(0, 3);
  }

  elPaletteSearch.addEventListener("input", () => {
    const q = elPaletteSearch.value.trim().toLowerCase();
    $$(".palette-item").forEach((it) => {
      const txt = (it.dataset.type + " " + it.textContent).toLowerCase();
      it.classList.toggle("hidden", q && !txt.includes(q));
    });
  });

  // Drop on viewport
  elViewport.addEventListener("dragover", (e) => {
    if (e.dataTransfer.types.includes("piface/block-type")) {
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
    }
  });
  elViewport.addEventListener("drop", (e) => {
    const t = e.dataTransfer.getData("piface/block-type");
    if (!t) return;
    e.preventDefault();
    const p = clientToCanvas(e.clientX, e.clientY);
    addBlock(t, p.x - 60, p.y - 20);
  });

  // ============================================================
  // Block model
  // ============================================================
  function genId(type) {
    const prefix = type.replace(/[^a-z]/g, "").slice(0, 3) || "b";
    nextNumByType[prefix] = (nextNumByType[prefix] || 0) + 1;
    return `${prefix}${nextNumByType[prefix]}`;
  }
  function defaultParams(type) {
    const d = blockDefs[type];
    if (!d || !d.params) return {};
    const p = {};
    Object.entries(d.params).forEach(([k, def]) => { p[k] = def.default; });
    return p;
  }

  function addBlock(type, x, y, id, params) {
    if (!blockDefs[type]) return;
    const b = {
      id: id || genId(type),
      type,
      x: Math.round(x),
      y: Math.round(y),
      params: params || defaultParams(type),
    };
    if (blocks[b.id]) b.id = genId(type);  // collision guard
    blocks[b.id] = b;
    renderBlock(b);
    updateInfo();
    return b;
  }

  function deleteBlock(id) {
    if (!blocks[id]) return;
    delete blocks[id];
    connections = connections.filter(
      (c) => c.from[0] !== id && c.to[0] !== id
    );
    const el = $(`.block[data-block="${id}"]`);
    if (el) el.remove();
    if (selectedBlockId === id) {
      selectedBlockId = null;
      renderBlockProperties();
    }
    renderConnections();
    updateInfo();
  }

  function clearCanvas() {
    if (Object.keys(blocks).length === 0) return;
    if (!confirm("Alle Blöcke und Verbindungen löschen?")) return;
    blocks = {};
    connections = [];
    selectedBlockId = null;
    selectedConnIdx = null;
    pendingConn = null;
    nextNumByType = {};
    elBlocksLayer.innerHTML = "";
    renderConnections();
    renderBlockProperties();
    updateInfo();
  }
  $("#btn-clear-canvas").addEventListener("click", clearCanvas);

  // ============================================================
  // Rendering — block DOM
  // ============================================================
  function renderBlock(b) {
    let el = $(`.block[data-block="${b.id}"]`);
    if (!el) {
      el = mk("div", `block type-${b.type}`);
      el.dataset.block = b.id;
      el.addEventListener("mousedown", (e) => {
        if (e.button !== 0) return;
        if (e.target.closest(".port")) return;  // port handles its own
        // Selection on click
        selectBlock(b.id);
        e.stopPropagation();
      });
      elBlocksLayer.appendChild(el);
    }
    const d = blockDefs[b.type];
    const inputs = (d.inputs || []).map((p) =>
      `<div class="port in" data-port="${p}" data-side="in">
         <span class="port-dot"></span><span class="port-label">${p}</span>
       </div>`).join("");
    const outputs = (d.outputs || []).map((p) =>
      `<div class="port out" data-port="${p}" data-side="out">
         <span class="port-dot"></span><span class="port-label">${p}</span>
       </div>`).join("");
    el.innerHTML = `
      <div class="block-header">
        <span class="b-type">${d.label}</span>
        <span class="b-tag">${b.id}</span>
      </div>
      <div class="block-body">
        <div class="ports-in">${inputs}</div>
        <div class="ports-out">${outputs}</div>
      </div>
      <div class="block-summary">${blockSummary(b)}</div>`;
    el.style.left = b.x + "px";
    el.style.top = b.y + "px";

    // Header drag
    const header = el.querySelector(".block-header");
    header.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      selectBlock(b.id);
      const startMx = e.clientX, startMy = e.clientY;
      const startBx = b.x, startBy = b.y;
      const onMove = (ev) => {
        b.x = Math.round(startBx + (ev.clientX - startMx) / zoom);
        b.y = Math.round(startBy + (ev.clientY - startMy) / zoom);
        el.style.left = b.x + "px";
        el.style.top = b.y + "px";
        renderConnections();
      };
      const onUp = () => {
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
      };
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    });

    // Port click handlers
    el.querySelectorAll(".port").forEach((portEl) => {
      portEl.addEventListener("mousedown", (e) => e.stopPropagation());
      portEl.addEventListener("click", (e) => {
        e.stopPropagation();
        const port = portEl.dataset.port;
        const isOut = portEl.dataset.side === "out";
        handlePortClick(b.id, port, isOut);
      });
    });

    el.classList.toggle("selected", b.id === selectedBlockId);
    refreshLiveOnBlock(b.id);
  }

  function blockSummary(b) {
    if (b.type === "input")  return `Pin ${b.params.pin}`;
    if (b.type === "output") return `Pin ${b.params.pin}`;
    if (b.type === "ton" || b.type === "tof") return `${b.params.delay_ms} ms`;
    if (b.type === "tp")        return `${b.params.pulse_ms} ms`;
    if (b.type === "stairwell") return `${(b.params.duration_ms / 1000).toFixed(1)} s`;
    if (b.type === "blinker")   return `${b.params.on_ms}/${b.params.off_ms} ms`;
    if (b.type === "counter")   return `≥ ${b.params.threshold}`;
    if (b.type === "marker")    return b.params.name || "";
    if (b.type === "schedule")  return `${b.params.on_time}-${b.params.off_time}`;
    return "";
  }

  function renderAllBlocks() {
    elBlocksLayer.innerHTML = "";
    Object.values(blocks).forEach(renderBlock);
  }

  // ============================================================
  // Selection
  // ============================================================
  function selectBlock(id) {
    selectedBlockId = id;
    selectedConnIdx = null;
    $$(".block.selected").forEach((el) => el.classList.remove("selected"));
    $$(".editor-svg path.selected").forEach((el) => el.classList.remove("selected"));
    if (id) {
      const el = $(`.block[data-block="${id}"]`);
      if (el) el.classList.add("selected");
    }
    renderBlockProperties();
  }
  function selectConn(idx) {
    selectedBlockId = null;
    selectedConnIdx = idx;
    $$(".block.selected").forEach((el) => el.classList.remove("selected"));
    $$(".editor-svg path.selected").forEach((el) => el.classList.remove("selected"));
    const path = $(`.editor-svg path[data-conn-idx="${idx}"]`);
    if (path) path.classList.add("selected");
    renderBlockProperties();
  }
  function deselectAll() {
    selectedBlockId = null;
    selectedConnIdx = null;
    $$(".block.selected").forEach((el) => el.classList.remove("selected"));
    $$(".editor-svg path.selected").forEach((el) => el.classList.remove("selected"));
    renderBlockProperties();
  }

  // ============================================================
  // Connections
  // ============================================================
  function portCanvasPos(blockId, portName, isOut) {
    const blockEl = $(`.block[data-block="${blockId}"]`);
    if (!blockEl) return null;
    const portEl = blockEl.querySelector(
      `.port[data-port="${portName}"][data-side="${isOut ? "out" : "in"}"] .port-dot`
    );
    if (!portEl) return null;
    const canvasRect = elCanvas.getBoundingClientRect();
    const r = portEl.getBoundingClientRect();
    return {
      x: (r.left + r.width / 2 - canvasRect.left) / zoom,
      y: (r.top + r.height / 2 - canvasRect.top) / zoom,
    };
  }

  function bezierPath(x1, y1, x2, y2) {
    const dx = Math.max(40, Math.abs(x2 - x1) * 0.5);
    return `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
  }

  function renderConnections() {
    elSvgConns.innerHTML = "";
    connections.forEach((c, idx) => {
      const a = portCanvasPos(c.from[0], c.from[1], true);
      const b = portCanvasPos(c.to[0], c.to[1], false);
      if (!a || !b) return;
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("d", bezierPath(a.x, a.y, b.x, b.y));
      path.setAttribute("class", "conn");
      path.setAttribute("data-conn-idx", idx);
      // active when source output is high
      const live = liveState[c.from[0]];
      if (live && live.out && live.out[c.from[1]] === true) path.classList.add("active");
      if (idx === selectedConnIdx) path.classList.add("selected");
      path.addEventListener("click", (e) => {
        e.stopPropagation();
        selectConn(idx);
      });
      elSvgConns.appendChild(path);
    });
    // mark connected ports
    $$(".port-dot").forEach((d) => d.classList.remove("connected"));
    connections.forEach((c) => {
      const a = $(`.block[data-block="${c.from[0]}"] .port[data-port="${c.from[1]}"][data-side="out"] .port-dot`);
      const b = $(`.block[data-block="${c.to[0]}"] .port[data-port="${c.to[1]}"][data-side="in"] .port-dot`);
      if (a) a.classList.add("connected");
      if (b) b.classList.add("connected");
    });
  }

  function handlePortClick(bid, port, isOut) {
    if (!pendingConn) {
      if (!isOut) return;  // must start from output
      const p = portCanvasPos(bid, port, true);
      if (!p) return;
      pendingConn = { from: [bid, port], startX: p.x, startY: p.y };
      markPendingStart(bid, port, true);
    } else {
      if (isOut) {
        // restart pending
        cancelPending();
        return handlePortClick(bid, port, true);
      }
      // complete connection
      addConnection(pendingConn.from[0], pendingConn.from[1], bid, port);
      cancelPending();
    }
  }

  function markPendingStart(bid, port, isOut) {
    $$(".port-dot.pending-start").forEach((d) => d.classList.remove("pending-start"));
    const el = $(`.block[data-block="${bid}"] .port[data-port="${port}"][data-side="${isOut ? "out" : "in"}"] .port-dot`);
    if (el) el.classList.add("pending-start");
  }
  function cancelPending() {
    pendingConn = null;
    elPending.setAttribute("d", "");
    $$(".port-dot.pending-start").forEach((d) => d.classList.remove("pending-start"));
  }

  function addConnection(fb, fp, tb, tp) {
    if (fb === tb) return;
    // remove any existing connection to that input (input ports = single-source)
    connections = connections.filter((c) => !(c.to[0] === tb && c.to[1] === tp));
    connections.push({ from: [fb, fp], to: [tb, tp] });
    renderConnections();
  }

  function deleteConnection(idx) {
    if (idx == null) return;
    connections.splice(idx, 1);
    selectedConnIdx = null;
    renderConnections();
  }

  // track mouse for paste-at-cursor
  elViewport.addEventListener("mousemove", (e) => {
    mouseX = e.clientX;
    mouseY = e.clientY;
    if (!pendingConn) return;
    const p = clientToCanvas(e.clientX, e.clientY);
    elPending.setAttribute("d", bezierPath(pendingConn.startX, pendingConn.startY, p.x, p.y));
  });
  elViewport.addEventListener("click", (e) => {
    if (e.target === elViewport) {
      cancelPending();
      deselectAll();
    }
  });

  // ============================================================
  // Undo / Redo / Copy / Paste
  // ============================================================
  function snapshot() {
    return JSON.parse(JSON.stringify({
      blocks,
      connections,
      nextNumByType,
    }));
  }
  function restore(snap) {
    blocks = JSON.parse(JSON.stringify(snap.blocks));
    connections = JSON.parse(JSON.stringify(snap.connections));
    nextNumByType = JSON.parse(JSON.stringify(snap.nextNumByType));
    elBlocksLayer.innerHTML = "";
    Object.values(blocks).forEach(renderBlock);
    selectedBlockId = null;
    selectedConnIdx = null;
    renderConnections();
    renderBlockProperties();
    updateInfo();
  }
  function pushUndo() {
    if (suppressUndo) return;
    undoStack.push(snapshot());
    if (undoStack.length > MAX_UNDO) undoStack.shift();
    redoStack.length = 0;
  }
  function undo() {
    if (!undoStack.length) return;
    redoStack.push(snapshot());
    restore(undoStack.pop());
  }
  function redoOp() {
    if (!redoStack.length) return;
    undoStack.push(snapshot());
    restore(redoStack.pop());
  }
  function doCopy() {
    if (!selectedBlockId || !blocks[selectedBlockId]) return;
    clipboard = JSON.parse(JSON.stringify(blocks[selectedBlockId]));
  }
  function doPaste() {
    if (!clipboard) return;
    pushUndo();
    const p = clientToCanvas(mouseX, mouseY);
    const offset = (p && Number.isFinite(p.x)) ? p : { x: clipboard.x + 30, y: clipboard.y + 30 };
    const b = addBlock(clipboard.type, offset.x, offset.y, undefined,
                       JSON.parse(JSON.stringify(clipboard.params || {})));
    if (b) selectBlock(b.id);
  }

  // wrap mutators to record undo
  const _origAddBlock = addBlock;
  const _origDeleteBlock = deleteBlock;
  const _origAddConnection = addConnection;
  const _origDeleteConnection = deleteConnection;
  addBlock = function(type, x, y, id, params) {
    // Don't push when restoring -- restore() bypasses this wrapper
    pushUndo();
    return _origAddBlock(type, x, y, id, params);
  };
  deleteBlock = function(id) { pushUndo(); return _origDeleteBlock(id); };
  addConnection = function(fb, fp, tb, tp) { pushUndo(); return _origAddConnection(fb, fp, tb, tp); };
  deleteConnection = function(idx) { pushUndo(); return _origDeleteConnection(idx); };

  // ============================================================
  // Keyboard
  // ============================================================
  window.addEventListener("keydown", (e) => {
    if (!document.querySelector(".logic-view.active")) return;
    const tag = (e.target.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select") return;
    if ((e.ctrlKey || e.metaKey) && !e.shiftKey && e.key.toLowerCase() === "z") {
      undo(); e.preventDefault(); return;
    }
    if ((e.ctrlKey || e.metaKey) && (e.key.toLowerCase() === "y" ||
        (e.shiftKey && e.key.toLowerCase() === "z"))) {
      redoOp(); e.preventDefault(); return;
    }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "c") {
      doCopy(); e.preventDefault(); return;
    }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "v") {
      doPaste(); e.preventDefault(); return;
    }
    if (e.key === "Delete" || e.key === "Backspace") {
      if (selectedBlockId) { deleteBlock(selectedBlockId); e.preventDefault(); }
      else if (selectedConnIdx != null) { deleteConnection(selectedConnIdx); e.preventDefault(); }
    }
    if (e.key === "Escape") {
      cancelPending();
      deselectAll();
    }
  });

  // ============================================================
  // Properties panel
  // ============================================================
  function renderBlockProperties() {
    if (selectedBlockId && blocks[selectedBlockId]) {
      const b = blocks[selectedBlockId];
      const d = blockDefs[b.type];
      let html = `<div class="block-info"><strong>${d.label}</strong>  <span class="hint">id: ${b.id}</span><br>
        <span class="hint">${d.help || ""}</span></div>`;
      Object.entries(d.params || {}).forEach(([k, def]) => {
        const val = b.params[k] ?? def.default ?? "";
        if (def.type === "int") {
          html += `<div class="prop-row">
            <label>${def.label || k}</label>
            <input type="number" data-pkey="${k}" value="${val}"
              ${def.min !== undefined ? `min="${def.min}"` : ""}
              ${def.max !== undefined ? `max="${def.max}"` : ""}>
          </div>`;
        } else {
          html += `<div class="prop-row">
            <label>${def.label || k}</label>
            <input type="text" data-pkey="${k}" value="${String(val).replace(/"/g, "&quot;")}">
          </div>`;
        }
      });
      html += `<div class="prop-row delete-row">
        <button class="btn btn-danger" id="btn-delete-block">🗑 Block löschen</button>
      </div>`;
      elBlockProps.innerHTML = html;
      $$("[data-pkey]", elBlockProps).forEach((inp) => {
        inp.addEventListener("input", () => {
          const k = inp.dataset.pkey;
          let v = inp.value;
          const def = d.params[k];
          if (def.type === "int") v = parseInt(v, 10);
          b.params[k] = v;
          // refresh summary
          const summary = $(`.block[data-block="${b.id}"] .block-summary`);
          if (summary) summary.textContent = blockSummary(b);
        });
      });
      $("#btn-delete-block").addEventListener("click", () => deleteBlock(b.id));
    } else if (selectedConnIdx != null && connections[selectedConnIdx]) {
      const c = connections[selectedConnIdx];
      elBlockProps.innerHTML = `
        <div class="block-info">
          <strong>Verbindung</strong><br>
          <span class="hint">${c.from[0]}.${c.from[1]} → ${c.to[0]}.${c.to[1]}</span>
        </div>
        <div class="prop-row">
          <button class="btn btn-danger" id="btn-del-conn">🗑 Verbindung löschen</button>
        </div>`;
      $("#btn-del-conn").addEventListener("click", () => deleteConnection(selectedConnIdx));
    } else {
      elBlockProps.innerHTML = `<p class="hint">Wähle einen Block durch Anklicken.</p>`;
    }
  }

  function updateInfo() {
    const nb = Object.keys(blocks).length;
    const nc = connections.length;
    elEditorInfo.textContent = `${nb} Block${nb === 1 ? "" : "e"}, ${nc} Verbindung${nc === 1 ? "" : "en"}` +
                               (currentProgramName ? `  ·  ${currentProgramName}` : "");
  }

  // ============================================================
  // Live state from engine
  // ============================================================
  function refreshLiveOnBlock(bid) {
    const blockEl = $(`.block[data-block="${bid}"]`);
    if (!blockEl) return;
    const s = liveState[bid];
    blockEl.classList.toggle("live-active",
      !!s && Object.values(s.out || {}).some(v => v === true));
    $$(".port-dot", blockEl).forEach((d) => d.classList.remove("active"));
    if (!s) return;
    Object.entries(s.in || {}).forEach(([p, v]) => {
      if (v === true) {
        const el = blockEl.querySelector(`.port[data-port="${p}"][data-side="in"] .port-dot`);
        if (el) el.classList.add("active");
      }
    });
    Object.entries(s.out || {}).forEach(([p, v]) => {
      if (v === true) {
        const el = blockEl.querySelector(`.port[data-port="${p}"][data-side="out"] .port-dot`);
        if (el) el.classList.add("active");
      }
    });
  }
  function refreshAllLive() {
    Object.keys(blocks).forEach(refreshLiveOnBlock);
    renderConnections();
  }

  // ============================================================
  // Program load/save
  // ============================================================
  function currentProgram() {
    return {
      name: elProgramName.value.trim() || currentProgramName || "unbenannt",
      blocks: Object.values(blocks),
      connections: connections.map((c) => ({ from: c.from, to: c.to })),
    };
  }

  function loadProgram(p) {
    suppressUndo = true;
    try {
      blocks = {};
      connections = [];
      nextNumByType = {};
      elBlocksLayer.innerHTML = "";
      (p.blocks || []).forEach((b) => {
        addBlock(b.type, b.x || 100, b.y || 100, b.id, b.params || {});
        const m = /^([a-z]+)(\d+)$/.exec(b.id);
        if (m) {
          const k = m[1];
          nextNumByType[k] = Math.max(nextNumByType[k] || 0, parseInt(m[2], 10));
        }
      });
      connections = (p.connections || []).map((c) => ({ from: c.from, to: c.to }));
      currentProgramName = p.name || null;
      elProgramName.value = currentProgramName || "";
      selectedBlockId = null;
      selectedConnIdx = null;
      renderConnections();
      renderBlockProperties();
      updateInfo();
      undoStack.length = 0;
      redoStack.length = 0;
    } finally {
      suppressUndo = false;
    }
  }

  function refreshProgramSelect() {
    const cur = elProgramSelect.value;
    elProgramSelect.innerHTML = `<option value="">– laden –</option>`;
    Object.keys(programs).sort().forEach((name) => {
      const o = mk("option", null, name);
      o.value = name;
      if (name === cur) o.selected = true;
      elProgramSelect.appendChild(o);
    });
  }

  elProgramSelect.addEventListener("change", () => {
    const n = elProgramSelect.value;
    if (n && programs[n]) {
      loadProgram(programs[n]);
    }
  });

  $("#btn-save-program").addEventListener("click", () => {
    const name = elProgramName.value.trim();
    if (!name) { alert("Bitte einen Programm-Namen eingeben."); return; }
    socket.emit("save_program", { name, program: currentProgram() });
    currentProgramName = name;
    updateInfo();
  });

  $("#btn-new-program").addEventListener("click", () => {
    if (Object.keys(blocks).length && !confirm("Aktuelles Programm verwerfen?")) return;
    blocks = {};
    connections = [];
    nextNumByType = {};
    currentProgramName = null;
    elBlocksLayer.innerHTML = "";
    elProgramName.value = "";
    elProgramSelect.value = "";
    renderConnections();
    renderBlockProperties();
    updateInfo();
  });

  $("#btn-delete-program").addEventListener("click", () => {
    const name = elProgramName.value.trim() || elProgramSelect.value;
    if (!name) return;
    if (!confirm(`Programm "${name}" wirklich löschen?`)) return;
    socket.emit("delete_program", { name });
  });

  $("#btn-export-program").addEventListener("click", () => {
    const prog = currentProgram();
    const blob = new Blob([JSON.stringify(prog, null, 2)], {type: "application/json"});
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${(prog.name || "programm").replace(/[^a-z0-9-_]+/gi, "_")}.json`;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });

  $("#btn-import-program").addEventListener("click", () => {
    $("#import-file").click();
  });

  $("#import-file").addEventListener("change", async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    try {
      const text = await f.text();
      const prog = JSON.parse(text);
      if (!prog || !Array.isArray(prog.blocks)) {
        alert("Datei sieht nicht wie ein Programm aus."); return;
      }
      if (Object.keys(blocks).length && !confirm("Editor überschreiben?")) return;
      loadProgram(prog);
      if (prog.name) elProgramName.value = prog.name;
    } catch (err) { alert("Import fehlgeschlagen: " + err); }
    e.target.value = "";
  });

  // ============================================================
  // Run / Stop
  // ============================================================
  $("#btn-run-program").addEventListener("click", () => {
    const name = elProgramName.value.trim();
    if (name) {
      // save current state first, then run by name
      socket.emit("save_program", { name, program: currentProgram() });
      currentProgramName = name;
      setTimeout(() => socket.emit("run_program", { name }), 100);
    } else {
      alert("Bitte erst Programm-Namen eingeben und speichern.");
    }
  });
  $("#btn-stop-program").addEventListener("click", () => {
    socket.emit("stop_program");
  });

  function setEngineStatus(running, name, error) {
    engine.running = running;
    engine.name = name;
    elEngineStatus.className = "engine-status " + (error ? "error" : running ? "running" : "idle");
    elEngineStatus.textContent = error
      ? `Fehler: ${error}`
      : running
        ? `▶ Läuft: ${name || "?"}`
        : "Engine: gestoppt";
    if (!running) {
      liveState = {};
      refreshAllLive();
    }
  }

  // ============================================================
  // Socket wiring
  // ============================================================
  socket.on("block_defs", (defs) => {
    blockDefs = defs || {};
    renderPalette();
  });
  socket.on("programs", (progs) => {
    programs = progs || {};
    refreshProgramSelect();
  });
  socket.on("engine_status", (s) => {
    setEngineStatus(s.running, s.program_name, s.error);
  });
  socket.on("engine_block_states", (states) => {
    liveState = states || {};
    refreshAllLive();
  });
  socket.on("state", (s) => {
    if (s.engine) setEngineStatus(s.engine.running, s.engine.program_name, null);
  });

  // ============================================================
  // Init when logic tab is opened (lazy-fetch is harmless)
  // ============================================================
  function lazyInit() {
    if (Object.keys(blockDefs).length === 0) socket.emit("get_block_defs");
    socket.emit("list_programs");
  }
  window.addEventListener("piface:tab-changed", (e) => {
    if (e.detail.view === "logic") setTimeout(lazyInit, 30);
  });
  // also fetch once at startup (so palette is ready immediately)
  if (socket.connected) lazyInit();
  socket.on("connect", lazyInit);
})();
