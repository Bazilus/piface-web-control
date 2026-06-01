// shared globals so logic.js can use the same socket connection
window.PIFACE = window.PIFACE || {};

(() => {
  const socket = io({ transports: ["websocket", "polling"] });
  window.PIFACE.socket = socket;

  const $ = (sel) => document.querySelector(sel);
  const make = (tag, cls, html) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (html !== undefined) el.innerHTML = html;
    return el;
  };

  const state = {
    outputs: 0,
    inputs: 0,
    player: { running: false, name: null, step: 0 },
    patterns: {},
    editorSteps: [],
  };

  // ---------- build static grids ----------
  const outputsGrid = $("#outputs-grid");
  for (let i = 0; i < 8; i++) {
    const isRelay = i === 0 || i === 1;
    const el = make("div", "output" + (isRelay ? " is-relay" : ""));
    el.dataset.idx = i;
    el.innerHTML = `
      <span class="num">${i}</span>
      <span class="lbl">
        <span class="type">${isRelay ? "" : "Output"}</span>
        <span class="val">AUS</span>
      </span>`;
    el.addEventListener("click", () => socket.emit("toggle_output", { index: i }));
    outputsGrid.appendChild(el);
  }

  const inputsGrid = $("#inputs-grid");
  for (let i = 0; i < 8; i++) {
    const isSwitch = i <= 3;
    const el = make("div", "input" + (isSwitch ? " is-switch" : ""));
    el.dataset.idx = i;
    el.innerHTML = `
      <span class="num">${i}</span>
      <span class="lbl">${isSwitch ? (i + 1) : "Input"}</span>`;
    inputsGrid.appendChild(el);
  }

  // ---------- render helpers ----------
  function renderOutputs(value) {
    state.outputs = value;
    document.querySelectorAll(".output").forEach((el) => {
      const idx = +el.dataset.idx;
      const on = !!(value & (1 << idx));
      el.classList.toggle("on", on);
      el.querySelector(".val").textContent = on ? "EIN" : "AUS";
    });
  }
  function renderInputs(value) {
    state.inputs = value;
    document.querySelectorAll(".input").forEach((el) => {
      const idx = +el.dataset.idx;
      el.classList.toggle("on", !!(value & (1 << idx)));
    });
  }
  function renderPlayer(p) {
    state.player = p;
    const lbl = $("#player-label");
    if (p.running) {
      lbl.parentElement.classList.add("active");
      lbl.textContent = `▶ ${p.name}  (Schritt ${p.step + 1})`;
    } else {
      lbl.parentElement.classList.remove("active");
      lbl.textContent = "Pattern: —";
    }
    document.querySelectorAll(".pattern-chip").forEach((c) => {
      c.classList.toggle("playing", p.running && c.dataset.name === p.name);
    });
  }
  function renderPatterns(patterns) {
    state.patterns = patterns;
    const list = $("#pattern-list");
    list.innerHTML = "";
    Object.keys(patterns).sort().forEach((name) => {
      const chip = make("span", "pattern-chip");
      chip.dataset.name = name;
      chip.innerHTML = `<span class="play">▶ ${name}</span> <span class="x" title="löschen">✕</span>`;
      chip.querySelector(".play").addEventListener("click", () =>
        socket.emit("play_pattern", { name })
      );
      chip.querySelector(".x").addEventListener("click", (e) => {
        e.stopPropagation();
        if (confirm(`Pattern "${name}" wirklich löschen?`)) {
          socket.emit("delete_pattern", { name });
        }
      });
      list.appendChild(chip);
    });
    renderPlayer(state.player);
  }

  // ---------- event log ----------
  const eventList = $("#event-list");
  function appendEvent(entry, prepend = true) {
    const row = make("div", `e ${entry.kind}`);
    const ts = entry.ts.split("T")[1] || "";
    let body = entry.kind;
    if (entry.kind === "input")
      body = `IN${entry.index}=${entry.value}`;
    else if (entry.kind === "output_toggle" || entry.kind === "output_set")
      body = `OUT${entry.index}=${(entry.outputs >>> 0).toString(2).padStart(8, "0")}`;
    else if (entry.kind === "output_all")
      body = `OUT*=${(entry.outputs >>> 0).toString(2).padStart(8, "0")}`;
    else if (entry.kind === "pattern_start")
      body = `▶ Pattern "${entry.name}" (${entry.steps} Schritte)`;
    else if (entry.kind === "pattern_stop")
      body = `⏹ Pattern stopped`;
    else if (entry.kind === "pattern_save")
      body = `💾 Pattern "${entry.name}" gespeichert`;
    else if (entry.kind === "pattern_delete")
      body = `🗑 Pattern "${entry.name}" gelöscht`;
    row.innerHTML = `<span class="ts">${ts}</span>${body}`;
    if (prepend) eventList.prepend(row);
    else eventList.appendChild(row);
    while (eventList.children.length > 200) {
      eventList.removeChild(eventList.lastChild);
    }
  }

  // ---------- pattern editor ----------
  const editorStepsEl = $("#editor-steps");
  function renderEditor() {
    editorStepsEl.innerHTML = "";
    state.editorSteps.forEach((step, i) => {
      const row = make("div", "step");
      const idxEl = make("div", "step-idx", String(i + 1));
      const ledsEl = make("div", "step-leds");
      for (let b = 0; b < 8; b++) {
        const led = make("div", "step-led" + ((step.outputs >> b) & 1 ? " on" : ""));
        led.dataset.bit = b;
        led.addEventListener("click", () => {
          state.editorSteps[i].outputs ^= 1 << b;
          state.editorSteps[i].outputs &= 0xff;
          renderEditor();
        });
        ledsEl.appendChild(led);
      }
      const delayEl = make("input", "step-delay");
      delayEl.type = "number";
      delayEl.min = "10";
      delayEl.max = "60000";
      delayEl.step = "10";
      delayEl.value = step.delay_ms;
      delayEl.addEventListener("change", () => {
        state.editorSteps[i].delay_ms = Math.max(10, +delayEl.value || 100);
      });
      const rmEl = make("button", "step-remove", "✕");
      rmEl.addEventListener("click", () => {
        state.editorSteps.splice(i, 1);
        renderEditor();
      });
      row.appendChild(idxEl);
      row.appendChild(ledsEl);
      row.appendChild(delayEl);
      row.appendChild(rmEl);
      editorStepsEl.appendChild(row);
    });
  }

  $("#btn-add-step").addEventListener("click", () => {
    state.editorSteps.push({ outputs: 0, delay_ms: 200 });
    renderEditor();
  });
  $("#btn-clear-editor").addEventListener("click", () => {
    state.editorSteps = [];
    $("#new-pattern-name").value = "";
    renderEditor();
  });
  $("#btn-save-pattern").addEventListener("click", () => {
    const name = $("#new-pattern-name").value.trim();
    if (!name) { alert("Pattern-Name fehlt"); return; }
    if (state.editorSteps.length === 0) { alert("Mindestens ein Schritt nötig"); return; }
    socket.emit("save_pattern", { name, steps: state.editorSteps });
  });

  // ---------- header buttons ----------
  $("#btn-all-on").addEventListener("click", () => socket.emit("set_all", { value: 0xff }));
  $("#btn-all-off").addEventListener("click", () => socket.emit("set_all", { value: 0x00 }));
  $("#btn-stop").addEventListener("click", () => socket.emit("stop_pattern"));
  $("#btn-clear-log").addEventListener("click", () => {
    eventList.innerHTML = "";
    socket.emit("clear_events");
  });

  // ---------- socket wiring ----------
  socket.on("connect", () => {
    $("#status-dot").classList.add("on");
    $("#status-dot").classList.remove("off");
    $("#status-text").textContent = "verbunden";
  });
  socket.on("disconnect", () => {
    $("#status-dot").classList.remove("on");
    $("#status-dot").classList.add("off");
    $("#status-text").textContent = "getrennt";
  });
  socket.on("state", (s) => {
    renderOutputs(s.outputs);
    renderInputs(s.inputs);
    renderPlayer(s.player);
    eventList.innerHTML = "";
    (s.events || []).slice().reverse().forEach((e) => appendEvent(e, false));
    // newest at top: rebuild
    eventList.innerHTML = "";
    (s.events || []).forEach((e) => appendEvent(e, false));
  });
  socket.on("outputs", (d) => renderOutputs(d.value));
  socket.on("inputs",  (d) => renderInputs(d.value));
  socket.on("player",  renderPlayer);
  socket.on("patterns", renderPatterns);
  socket.on("event",   (e) => appendEvent(e, true));
  socket.on("error",   (e) => alert(e.message || "Fehler"));

  // ---------- test switches ----------
  const testGrid = $("#test-switches");
  let testSwitches = 0;
  function renderTestSwitches() {
    testGrid.innerHTML = "";
    for (let i = 0; i < 8; i++) {
      const el = make("div", "test-switch" + ((testSwitches >> i) & 1 ? " on" : ""));
      el.dataset.idx = i;
      el.innerHTML = `<span class="ts-idx">T${i}</span><span class="ts-lbl">${(testSwitches >> i) & 1 ? "EIN" : "AUS"}</span>`;
      el.addEventListener("click", () => {
        const on = !((testSwitches >> i) & 1);
        socket.emit("set_test_switch", { index: i, on });
      });
      testGrid.appendChild(el);
    }
  }
  renderTestSwitches();
  socket.on("test_switches", (d) => { testSwitches = d.value; renderTestSwitches(); });

  // ---------- stats ----------
  const elStatsToggles = $("#stats-toggles");
  const elStatsOntime  = $("#stats-ontime");
  const elStatsInputs  = $("#stats-inputs");
  const elStatsEngine  = $("#stats-engine");
  function fmtTime(seconds) {
    const s = Math.floor(seconds);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = s % 60;
    if (h > 0) return `${h}h ${m}m ${sec}s`;
    if (m > 0) return `${m}m ${sec}s`;
    return `${sec}s`;
  }
  function renderStats(s) {
    let rows = "";
    for (let i = 0; i < 8; i++) {
      rows += `<tr><td>Output ${i}${i<2?" (Relais)":""}</td><td>${(s.output_toggles||[])[i]||0}</td></tr>`;
    }
    elStatsToggles.innerHTML = rows;
    rows = "";
    for (let i = 0; i < 8; i++) {
      rows += `<tr><td>Output ${i}</td><td>${fmtTime((s.output_on_seconds||[])[i]||0)}</td></tr>`;
    }
    elStatsOntime.innerHTML = rows;
    rows = "";
    for (let i = 0; i < 8; i++) {
      rows += `<tr><td>Input ${i}${i<4?" (Switch)":""}</td><td>${(s.input_changes||[])[i]||0}</td></tr>`;
    }
    elStatsInputs.innerHTML = rows;
    elStatsEngine.innerHTML =
      `<div>Programm-Starts: <b>${s.engine_starts||0}</b></div>` +
      `<div>Letzter Start: <b>${s.started_at||"–"}</b></div>`;
  }
  socket.on("stats", renderStats);
  $("#btn-clear-stats").addEventListener("click", () => {
    if (confirm("Alle Statistiken zurücksetzen?")) socket.emit("clear_stats");
  });

  // ---------- oscilloscope ----------
  const scopeCanvas = $("#scope-canvas");
  const scopeLegend = $("#scope-legend");
  let scopeData = []; // [{t, in, out}]
  let scopePaused = false;
  const traceColors = [
    "#57e389","#5fdde5","#d29922","#b48eff","#f85149","#58a6ff","#fea93b","#8e96b5",
  ];
  function drawScope() {
    if (!scopeCanvas) return;
    const ctx = scopeCanvas.getContext("2d");
    const W = scopeCanvas.width, H = scopeCanvas.height;
    ctx.fillStyle = "#06080c";
    ctx.fillRect(0, 0, W, H);
    const channels = 16; // 8 in + 8 out
    const rowH = H / channels;
    // Horizontal lines per trace
    ctx.strokeStyle = "rgba(255,255,255,0.04)";
    ctx.lineWidth = 1;
    for (let i = 1; i < channels; i++) {
      ctx.beginPath();
      ctx.moveTo(0, i * rowH);
      ctx.lineTo(W, i * rowH);
      ctx.stroke();
    }
    if (scopeData.length < 2) return;
    const t0 = scopeData[0].t;
    const t1 = scopeData[scopeData.length - 1].t;
    const span = Math.max(0.5, t1 - t0);
    for (let ch = 0; ch < channels; ch++) {
      const isInput = ch < 8;
      const bit = ch % 8;
      ctx.beginPath();
      ctx.lineWidth = 2;
      ctx.strokeStyle = isInput ? traceColors[bit] : traceColors[bit];
      ctx.globalAlpha = isInput ? 0.85 : 0.6;
      const yBase = ch * rowH + rowH - 4;
      const yTop = ch * rowH + 4;
      let started = false;
      scopeData.forEach((s) => {
        const x = ((s.t - t0) / span) * W;
        const byte = isInput ? s.in : s.out;
        const v = (byte >> bit) & 1;
        const y = v ? yTop : yBase;
        if (!started) { ctx.moveTo(x, y); started = true; } else { ctx.lineTo(x, y); }
      });
      ctx.stroke();
      ctx.globalAlpha = 1;
      // Label
      ctx.fillStyle = traceColors[bit];
      ctx.font = "10px monospace";
      ctx.fillText(isInput ? `I${bit}` : `Q${bit}`, 4, ch * rowH + rowH/2 + 3);
    }
  }
  function pushScope(sample) {
    scopeData.push(sample);
    while (scopeData.length > 300) scopeData.shift();
  }
  function pollScope() {
    if (!scopePaused) socket.emit("get_scope");
    setTimeout(pollScope, 300);
  }
  socket.on("scope", (data) => {
    scopeData = data || [];
    drawScope();
  });
  $("#btn-scope-pause").addEventListener("click", () => {
    scopePaused = !scopePaused;
    $("#btn-scope-pause").textContent = scopePaused ? "▶ Resume" : "⏸ Pause";
  });
  // Legend
  scopeLegend.innerHTML = "";
  for (let i = 0; i < 8; i++) {
    scopeLegend.appendChild(make("span", "legend-item",
      `<span class="swatch" style="background:${traceColors[i]}"></span>I${i}`));
  }
  for (let i = 0; i < 8; i++) {
    scopeLegend.appendChild(make("span", "legend-item",
      `<span class="swatch" style="background:${traceColors[i]};opacity:.6"></span>Q${i}`));
  }
  pollScope();

  // ---------- settings ----------
  let webhooks = [];
  let triggers = [];

  function renderWebhooks() {
    const list = $("#webhook-list");
    list.innerHTML = "";
    webhooks.forEach((u, i) => {
      const row = make("div", "webhook-row");
      row.innerHTML = `<input type="url" value="${u.replace(/"/g, "&quot;")}" data-idx="${i}">
        <button class="btn btn-danger btn-tiny" data-rm="${i}">✕</button>`;
      list.appendChild(row);
    });
    list.querySelectorAll("input").forEach((inp) => {
      inp.addEventListener("input", () => { webhooks[+inp.dataset.idx] = inp.value; });
    });
    list.querySelectorAll("button[data-rm]").forEach((b) => {
      b.addEventListener("click", () => { webhooks.splice(+b.dataset.rm, 1); renderWebhooks(); });
    });
  }
  $("#btn-webhook-add").addEventListener("click", () => {
    const v = $("#webhook-new").value.trim();
    if (v) { webhooks.push(v); $("#webhook-new").value = ""; renderWebhooks(); }
  });

  function renderTriggers() {
    const list = $("#trigger-list");
    list.innerHTML = "";
    triggers.forEach((t, i) => {
      const row = make("div", "trigger-row");
      row.innerHTML = `
        <input type="text" placeholder="Pattern-Name" value="${(t.name||"").replace(/"/g, "&quot;")}" data-k="name" data-idx="${i}">
        <input type="text" placeholder="Mask (0xFF)" value="${t.mask||0}" data-k="mask" data-idx="${i}">
        <input type="text" placeholder="Value (0xFF)" value="${t.value||0}" data-k="value" data-idx="${i}">
        <label style="font-size:12px;color:var(--text-dim)"><input type="checkbox" data-k="edge" data-idx="${i}" ${t.edge!==false?"checked":""}> Edge</label>
        <button class="btn btn-danger btn-tiny" data-rm="${i}">✕</button>`;
      list.appendChild(row);
    });
    list.querySelectorAll("input[data-k]").forEach((inp) => {
      inp.addEventListener("input", () => {
        const i = +inp.dataset.idx, k = inp.dataset.k;
        if (k === "name") triggers[i][k] = inp.value;
        else if (k === "edge") triggers[i][k] = inp.checked;
        else triggers[i][k] = parseInt(inp.value, 10) || 0;
      });
    });
    list.querySelectorAll("button[data-rm]").forEach((b) => {
      b.addEventListener("click", () => { triggers.splice(+b.dataset.rm, 1); renderTriggers(); });
    });
  }
  $("#btn-trigger-add").addEventListener("click", () => {
    triggers.push({ name: "", mask: 1, value: 1, edge: true });
    renderTriggers();
  });

  function fillSettings(s) {
    $("#set-auth-enabled").checked = !!s.auth_enabled;
    $("#set-auth-user").value = s.auth_user || "dirk";
    // passwords come back as boolean (true = already set) -- never echo them
    $("#set-auth-pass").placeholder = s.auth_password ? "•••• (gesetzt)" : "neues Passwort";
    $("#set-viewer-pass").placeholder = s.viewer_password ? "•••• (gesetzt)" : "(optional)";
    const m = s.mqtt || {};
    $("#set-mqtt-enabled").checked = !!m.enabled;
    $("#set-mqtt-host").value = m.host || "";
    $("#set-mqtt-port").value = m.port || 1883;
    $("#set-mqtt-user").value = m.user || "";
    $("#set-mqtt-pass").placeholder = m.password ? "•••• (gesetzt)" : "neues Passwort";
    $("#set-mqtt-prefix").value = m.topic_prefix || "piface";
    $("#set-mqtt-discovery").checked = m.ha_discovery !== false;
    const g = s.git_autopush || {};
    $("#set-git-enabled").checked = !!g.enabled;
    $("#set-git-remote").value = g.remote || "";
    $("#set-git-branch").value = g.branch || "main";
  }

  function readSettingsForm() {
    const s = {
      auth_enabled: $("#set-auth-enabled").checked,
      auth_user: $("#set-auth-user").value.trim(),
      mqtt: {
        enabled: $("#set-mqtt-enabled").checked,
        host: $("#set-mqtt-host").value.trim(),
        port: parseInt($("#set-mqtt-port").value, 10) || 1883,
        user: $("#set-mqtt-user").value.trim(),
        topic_prefix: $("#set-mqtt-prefix").value.trim() || "piface",
        ha_discovery: $("#set-mqtt-discovery").checked,
      },
      git_autopush: {
        enabled: $("#set-git-enabled").checked,
        remote: $("#set-git-remote").value.trim(),
        branch: $("#set-git-branch").value.trim() || "main",
      },
    };
    const ap = $("#set-auth-pass").value;
    if (ap) s.auth_password = ap;
    const vp = $("#set-viewer-pass").value;
    if (vp) s.viewer_password = vp;
    const mp = $("#set-mqtt-pass").value;
    if (mp) s.mqtt.password = mp;
    return s;
  }

  $("#btn-save-settings").addEventListener("click", async () => {
    try {
      const s = readSettingsForm();
      const r = await fetch("/api/settings", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(s),
      });
      if (!r.ok) throw new Error("HTTP " + r.status);
      // also save webhooks + triggers
      await fetch("/api/webhooks", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({urls: webhooks}),
      });
      await fetch("/api/triggers", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({triggers}),
      });
      alert("Gespeichert. MQTT-Bridge wurde ggf. neu gestartet.");
      // Re-fetch to update placeholders
      const r2 = await fetch("/api/settings");
      fillSettings(await r2.json());
      $("#set-auth-pass").value = "";
      $("#set-viewer-pass").value = "";
      $("#set-mqtt-pass").value = "";
    } catch (e) { alert("Fehler: " + e); }
  });

  $("#btn-backup-zip").addEventListener("click", () => {
    window.open("/api/backup", "_blank");
  });

  // Load settings + webhooks + triggers + stats on first tab visit
  async function ensureLoaded() {
    try {
      const [s, w, t, st] = await Promise.all([
        fetch("/api/settings").then(r => r.json()),
        fetch("/api/webhooks").then(r => r.json()),
        fetch("/api/triggers").then(r => r.json()),
        fetch("/api/stats").then(r => r.json()),
      ]);
      fillSettings(s);
      webhooks = w.urls || [];
      triggers = t.triggers || [];
      renderWebhooks();
      renderTriggers();
      renderStats(st);
    } catch (e) { console.warn("settings load:", e); }
  }
  let loadedOnce = false;
  window.addEventListener("piface:tab-changed", (e) => {
    if (!loadedOnce && (e.detail.view === "settings" || e.detail.view === "stats")) {
      loadedOnce = true;
      ensureLoaded();
    }
    if (e.detail.view === "stats") socket.emit("get_stats");
  });
  // also fetch when role is "admin" arrives quickly
  socket.on("connect", () => { setTimeout(() => { if (!loadedOnce) { loadedOnce = true; ensureLoaded(); } }, 300); });

  // ---------- engine status pill (header) ----------
  const enginePill = $("#header-engine-status");
  const engineText = $("#engine-status-text");
  function updateEnginePill(running, name) {
    if (running) {
      enginePill.classList.remove("hidden");
      enginePill.classList.add("active");
      engineText.textContent = `läuft: ${name || "?"}`;
    } else {
      enginePill.classList.add("hidden");
      enginePill.classList.remove("active");
    }
  }
  socket.on("state", (s) => {
    if (s.engine) updateEnginePill(s.engine.running, s.engine.program_name);
  });
  socket.on("engine_status", (s) => updateEnginePill(s.running, s.program_name));

  // ---------- tab switcher ----------
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      const view = btn.dataset.view;
      document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".view").forEach((v) => {
        v.classList.toggle("active", v.classList.contains(`${view}-view`));
      });
      window.dispatchEvent(new CustomEvent("piface:tab-changed", { detail: { view } }));
    });
  });
})();

